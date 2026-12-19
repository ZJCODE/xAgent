import tempfile
from pathlib import Path
import unittest

from xagent.components.message.sqlite_messages import MessageStorage
from xagent.core.context.models import ContextRequest
from xagent.core.context.retrieval import recall
from xagent.core.handlers.message import MessageHandler

from xagent.core.context.budget import Budget, ContextOverflow, estimate, fit


class BudgetTests(unittest.TestCase):
    def test_reserved_output(self):
        self.assertEqual(Budget(100, 100, 5).available("test", 20), 74)
        self.assertEqual(estimate({"type": "image_url", "url": "x" * 500000}), 1536)

    def test_window_with_fixed_instructions_and_tools(self):
        fixed = [[{"role": "system", "content": "word " * 800}],
                 [{"name": "lookup", "description": "tool " * 400}], {}]
        available = Budget(4096, 3000, 200).available(fixed, 500)
        self.assertGreater(available, 700)
        self.assertEqual(estimate("中文" * 100), 200)
        self.assertEqual(Budget(4096, 100, 50).available(fixed, 100), 0)
        self.assertEqual(fit(lambda history: history, ["now"], {}, "now", available)[0], ["now"])

    def test_drop_complete_layers_and_history(self):
        def render(history, **parts):
            return history + list(parts.values())

        result, stats = fit(render, ["x" * 100, "now"], {"memory_context": "y" * 100}, "now", 12)
        self.assertEqual(result, ["now", ""])
        self.assertEqual(stats["dropped"], ["memory_context", "history"])
        with self.assertRaises(ContextOverflow):
            fit(render, ["now"], {}, "now", 1)


    def test_shared_space_keeps_complete_layers(self):
        from xagent.core.context.budget import SOFT_TARGETS
        layers = {name: "中" * (limit + 1) for name, limit in SOFT_TARGETS.items()}
        result, metrics = fit(lambda history, **parts: history + list(parts.values()),
                              ["now"], layers, "now", 16000)
        self.assertEqual(result, ["now", *layers.values()])
        self.assertEqual(metrics["bounded"], [])
        self.assertEqual(metrics["dropped"], [])

    def test_whole_units_only_under_pressure(self):
        from xagent.core.context.budget import Entries
        for name in ("memory_context", "relationship_context", "notebook_context", "recalled"):
            with self.subTest(name=name):
                newest = name == "memory_context"
                kept = "title\nline one\nline two"
                removed = "obsolete\n" + "中" * 3000
                parts = [removed, kept] if newest else [kept, removed]
                layer = Entries(parts, "\n\n", newest_last=newest)
                out, metrics = fit(lambda history, **values: history + list(values.values()),
                                   ["now"], {name: layer}, "now", 40)
                self.assertEqual(out, ["now", kept])
                self.assertEqual(metrics["bounded"], [name])
                self.assertEqual(metrics["dropped"], [])
                self.assertEqual(len(layer.parts), 2)

    def test_impossible_entry_preserves_history_and_summary(self):
        from xagent.core.context.budget import Entries
        layers = dict(memory_context=Entries(["x" * 2000]), working_summary="complete summary")
        result, stats = fit(lambda history, **parts: history + list(parts.values()),
                            ["older", "now"], layers, "now", 100)
        self.assertEqual(result, ["older", "now", "", "complete summary"])
        self.assertEqual(stats["dropped"], ["memory_context"])

    def test_small_overflow_keeps_borrowed_space(self):
        from xagent.core.context.budget import Entries
        newest = "新" * 2700
        diary = Entries(["old entry", newest], newest_last=True)
        out, stats = fit(lambda history, **parts: history + list(parts.values()),
                         ["now"], {"memory_context": diary}, "now", 2711)
        self.assertEqual(out, ["now", newest])
        self.assertGreater(stats["layers"]["memory_context"], 2000)
        self.assertLessEqual(stats["estimated_tokens"], 2711)

    def test_resident_priority_and_limits(self):
        layers = dict(memory_context="diary", relationship_context="card",
                      notebook_context="note" * 50, recalled="quote" * 50)
        _, metrics = fit(lambda history, **parts: history + list(parts.values()),
                         ["now"], layers, "now", 40)
        self.assertEqual(metrics["dropped"], ["recalled", "notebook_context"])


class RecallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = MessageStorage(str(Path(tmp.name) / 'messages.db'))
        self.handler = MessageHandler(self.storage)

    async def say(self, text, who="a", channel="web", **kwargs):
        return await self.handler.store_user_message(text, who, channel=channel, **kwargs)

    async def test_boundaries(self):
        old = await self.say("我正在创业 <secret>")
        await self.say("创业 wrong-user", "b")
        await self.say("创业 wrong-channel", channel="voice")
        await self.say("创业 wrong-room", room_name="r")
        await self.say("创业 wrong-policy", metadata={"memory_policy":"never"})
        current = await self.say("终于拿到投资了")
        self.assertFalse((await recall(ContextRequest(self.handler, current, "a"), [current]))[0])
        current = await self.say("创业")
        req = ContextRequest(self.handler, current, "a")
        text, _ = await recall(req, [current])
        self.assertIn("创业 &lt;secret&gt;", text)
        self.assertNotIn("wrong", text)
        self.assertFalse((await recall(req, [old, current]))[0])
        current.room_name = "r"
        self.assertFalse((await recall(req, []))[0])

    async def test_resume_recall_ignores_later_rows_even_with_identical_timestamps(self):
        await self.say("robotics previous evidence", timestamp=100)
        current = await self.say("robotics", timestamp=100)
        await self.say("robotics later evidence", timestamp=100)
        request = ContextRequest(self.handler, current, "a", resumed=True)
        text, _ = await recall(request, [current])
        self.assertIn("previous evidence", text)
        self.assertNotIn("later evidence", text)

    async def test_newest_duplicate_and_long_excerpt(self):
        await self.say("robotics funding")
        await self.say("robotics funding")
        await self.say("x" * 900 + " robotics financing")
        current = await self.say("robotics")
        result, stats = await recall(ContextRequest(self.handler, current, "a"), [current])
        self.assertEqual(stats["selected"], 2)
        self.assertNotIn("messages:1 ", result)
        self.assertIn("robotics financing", result)

    async def test_deep_fts_and_clear(self):
        await self.say("机器人创业")
        for i in range(135):
            await self.say(f"unrelated {i}")
        current = await self.say("创业")
        request = ContextRequest(self.handler, current, "a")
        await self.storage.wait_for_index()
        self.assertIn("机器人", (await recall(request, [current]))[0])
        await self.storage.clear_messages()
        self.assertFalse((await recall(request, []))[0])

    async def history(self, current, terms, report=None):
        from xagent.core.context.audience import memory_scope
        from xagent.tools.memory_tool import create_search_memory_tool
        with memory_scope(current, self.storage, None, report=report):
            return str((await create_search_memory_tool(None)(terms, source="messages"))["results"])

    async def test_rank_before_limit_and_incremental(self):
        old = await self.say("星云计划的联络暗号是银杏六号")
        await self.storage.add_messages([
            old.model_copy(update={"content": f"其他项目的联络暗号是代号{i}", "metadata": {}})
            for i in range(1050)])
        current = await self.say("星云计划联络暗号")
        req = ContextRequest(self.handler, current, "a")
        await recall(req, [current])
        self.assertFalse(self.storage._recall_path.exists())
        await self.storage.wait_for_index()
        result, stats = await recall(req, [current])
        self.assertIn("银杏六号", result.splitlines()[1])
        self.assertLessEqual(stats["selected"], 3)
        self.assertLessEqual(stats["candidates"], 12)
        await self.say("新版Café-Atlas_4.2上线")
        await self.storage._index_task
        await self.storage.stop_indexing()
        current = await self.say("ATLAS")
        self.assertIn("上线", await self.history(current, ["café-atlas_4.2"]))
        self.assertIn("上线", await self.history(current, ["atlas"]))
        with self.storage._connect() as db:
            db.execute("DELETE FROM messages WHERE id=1")
        self.assertNotIn("银杏六号", await self.history(current, ["星云计划"]))

    async def test_resident_layers_and_covered_evidence(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from xagent.core.context.builder import ContextBuilder
        from xagent.core.working_context import WorkingContextView
        from xagent.core.tooling.manager import ToolManager
        await self.say("山谷手册 unique-806")
        await self.say("山谷手册 fresh-123")
        current = await self.say("山谷手册")
        report = {}
        builder = ContextBuilder(
            AsyncMock(return_value=""), AsyncMock(return_value="speaker-card"),
            lambda: "", AsyncMock(return_value=WorkingContextView("work-state", 1)), lambda names: "",
            SimpleNamespace(get_recent_context=AsyncMock(return_value="daily-entry")), 12, False,
            ToolManager(), None, 1024, ())
        request = ContextRequest(self.handler, current, "a", metrics=report)
        result = str((await builder.build(request))[-1])
        for value in ("unique-806", "fresh-123", "daily-entry", "speaker-card", "work-state"):
            self.assertEqual(result.count(value), 1)
        self.assertEqual(report["selected"], 1)
        current.room_name = "group"
        result = str((await builder.build(request))[-1])
        for value in ("daily-entry", "speaker-card", "work-state", "unique-806"):
            self.assertNotIn(value, result)

    async def test_recent_diary_cache(self):
        from datetime import date, timedelta
        from xagent.components.memory import MarkdownMemory
        diary = MarkdownMemory(str(self.storage.path.parent / "diary"))
        today = date.today()
        await diary.append_daily("Yesterday", today - timedelta(days=1))
        self.assertEqual(len(await diary.read_recent_dailies(2)), 1)
        await diary.append_daily("Today", today)
        self.assertEqual(len(await diary.read_recent_dailies(2)), 2)
        diary.daily_path(today).write_text("changed", encoding="utf8")
        self.assertEqual((await diary.read_recent_dailies(2))[-1][1], "changed")
        diary.daily_path(today).unlink()
        self.assertEqual(len(await diary.read_recent_dailies(2)), 1)

    async def test_search_metrics(self):
        await self.say("unique archive")
        current = await self.say("hello")
        report = {}
        await self.history(current, ["archive"], report)
        await self.history(current, ["absent"], report)
        self.assertEqual(report, {"searches": 2, "search_hits": 1})

    async def test_link_requires_binding(self):
        from xagent.components.memory import RelationshipStore
        store = RelationshipStore(str(self.storage.path.parent / "relationships"))
        await self.say("project robotics", "b", "voice")
        current = await self.say("robotics")
        req = ContextRequest(self.handler, current, "a")
        self.assertFalse((await recall(req, [current], store))[0])
        store.bindings = {"voice:b": "web:a"}
        self.assertIn("project robotics", (await recall(req, [current], store))[0])

    async def test_group_guard(self):
        from xagent.core.context.sharing import RoomMemoryGuard, MEMORY_TOOLS
        from xagent.core.tooling.guards import ToolCallContext, ToolDecision
        for name in MEMORY_TOOLS:
            ctx = ToolCallContext(name, {"user_id": "a"}, room_name="r")
            self.assertEqual((await RoomMemoryGuard().pre_execute(ctx)).decision, ToolDecision.DENY)

    async def test_builder_recalls_only_in_private_turns(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from xagent.core.context.builder import ContextBuilder
        from xagent.core.working_context import WorkingContextView
        from xagent.core.tooling.manager import ToolManager
        await self.say("robotics archived evidence")
        current = await self.say("robotics")
        request = ContextRequest(self.handler, current, "a")
        builder = ContextBuilder(
            AsyncMock(return_value=""), AsyncMock(return_value=""),
            lambda: "", AsyncMock(return_value=WorkingContextView()), lambda names: "",
            SimpleNamespace(get_recent_context=AsyncMock(return_value="")), 10, False,
            ToolManager(), None, 1024, ())
        self.handler.get_recent_messages = AsyncMock(return_value=[current])
        result = await builder.build(request)
        self.assertIn("archived evidence", str(result[-1]))
        current.room_name = "group"
        self.assertNotIn("archived evidence", str((await builder.build(request))[-1]))

    async def test_only_fully_attributed_judgments(self):
        from types import SimpleNamespace
        from xagent.components.memory import Note, NoteStore, MarkdownMemory
        from datetime import datetime
        old = await self.say("robotics project began")
        current = await self.say("robotics")
        notes = NoteStore(str(self.storage.path.parent / "notes"))
        valid = "robotics progress"
        invalid = "robotics unrelated private judgment"
        await notes.write(Note(id="202601010001", title="robotics", body=valid + "\n\n" + invalid,
                               source={"claims": {valid: [1], invalid: [1, 42]}}))
        diary = MarkdownMemory(str(self.storage.path.parent / "diary"))
        await diary.append_daily(old.content + " secret diary", datetime.fromtimestamp(old.timestamp).date())
        result, _ = await recall(ContextRequest(self.handler, current, "a"), [current],
                                 handler=SimpleNamespace(note_store=notes, memory=diary))
        self.assertIn(valid, result)
        self.assertNotIn(invalid, result)
        self.assertIn("Diary", result)
        self.assertNotIn("secret diary", result)

    async def test_corrupt_index_falls_back_and_rebuilds(self):
        from xagent.components.message.recall_index import rebuild
        await self.say("robotics funding")
        current = await self.say("robotics")
        request = ContextRequest(self.handler, current, "a")
        self.storage._recall_path.write_bytes(b"broken cache")
        self.assertIn("funding", (await recall(request, [current]))[0])
        self.assertEqual(rebuild(self.storage.path), 2)
        self.assertIn("funding", (await recall(request, [current]))[0])

    async def test_previous_december_and_dated_facts(self):
        from datetime import datetime
        from xagent.schemas import Message, RoleType
        for month, text in [(11, "深圳"), (12, "杭州")]:
            await self.storage.add_messages(Message(content=text, role=RoleType.USER, channel="web",
                sender_id="a", timestamp=datetime(2025, month, 10).timestamp()))
        current = await self.say("上个月住在哪里")
        current.timestamp = datetime(2026, 1, 2).timestamp()
        text, _ = await recall(ContextRequest(self.handler, current, "a"), [current])
        self.assertIn("杭州", text)
        self.assertNotIn("深圳", text)

    async def test_feishu_binding_and_timeout(self):
        from unittest.mock import AsyncMock
        await self.say("robotics other app", channel="feishu", metadata={"event_namespace":"feishu:b"})
        current = await self.say("robotics", channel="feishu", metadata={"event_namespace":"feishu:a"})
        request = ContextRequest(self.handler, current, "a")
        self.assertFalse((await recall(request, [current]))[0])
        self.storage.recall_history = AsyncMock(side_effect=TimeoutError)
        self.assertEqual((await recall(request, [current]))[1], {"unavailable": True})

    async def test_tools_check_explicit_message_sources(self):
        from xagent.components.memory import NoteStore, Note
        from xagent.tools.memory_tool import create_search_memory_tool, create_read_memory_tool
        from xagent.core.memory_access import MemoryAccess
        from xagent.core.context.audience import memory_scope, active_scope
        await self.say("robotics mine")
        await self.say("robotics private", "b")
        current = await self.say("robotics")
        notes = NoteStore(str(self.storage.path.parent / "notes"))
        for i, refs in enumerate(([1], [2], [1, 2])):
            body = f"claim {i}"
            await notes.write(Note(id=f"20260101000{i}", title=body, body=body,
                                   source={"claims": {body: refs}}))
        await notes.write(Note(id="202601010003", title="Diary", body="First.\n\nSecond.",
                               source={"diary": ["2026-01-01"], "messages": [2]}))
        await notes.write(Note(id="202601010004", title="Mine", body="First.\n\nSecond.",
                               source={"claims": {"First.": [1]}},
                               links=("202601010000", "202601010003")))
        search = create_search_memory_tool(MemoryAccess(notes=notes))
        read = create_read_memory_tool(MemoryAccess(notes=notes))
        history = create_search_memory_tool(None, message_storage=self.storage)
        with memory_scope(current, self.storage, None):
            self.assertEqual(len((await search(source="notes"))["results"]), 2)
            self.assertEqual((await read("notes:202601010003"))["status"], "not_found")
            opened = await read("notes:202601010004")
            self.assertEqual(opened["note"]["links"], ["202601010000"])
            self.assertEqual([n["ref"] for n in opened["neighbours"]], ["notes:202601010000"])
            self.assertEqual((await read("notes:202601010002"))["status"], "not_found")
            text = str((await history(["robotics"]))["results"])
            self.assertIn("mine", text)
            self.assertNotIn("private", text)
            await self.storage.clear_messages()
            self.assertEqual(len((await search(source="notes"))["results"]), 0)
        self.assertIsNone(active_scope.get())

    async def test_mixed_note_only_exposes_readable_paragraphs(self):
        from xagent.components.memory import NoteStore, Note
        from xagent.core.context.audience import active_scope, memory_scope
        from xagent.tools.memory_tool import create_search_memory_tool, create_read_memory_tool
        from xagent.core.memory_access import MemoryAccess

        await self.say("SQLite")
        await self.say("secret", "b")
        current = await self.say("SQLite")
        store = NoteStore(str(self.storage.path.parent / "notes"))
        claims = {"SQLite offline": [1], "secret": [2], "mixed": [1, 2], "missing": [999]}
        note = await store.create(Note(id="", title="secret", keys=("SQLite", "secret"),
                                       body="\n\n".join(claims), source={"claims": claims}))
        with memory_scope(current, self.storage, None):
            result = (await create_read_memory_tool(MemoryAccess(notes=store))("notes:" + note.id))["note"]
            self.assertEqual(result["body"], "SQLite offline")
            self.assertEqual(result["source"], {"claims": {"SQLite offline": [1]}, "messages": [1]})
            self.assertNotIn("secret", str(result))
            self.assertFalse((await create_search_memory_tool(MemoryAccess(notes=store))(["secret"], source="notes"))["results"])
            visible = await active_scope.get().notes(await store.snapshot())
            self.assertEqual(visible.recall("SQLite")[0].body, result["body"])
        self.assertEqual(await store.read(note.id), note)

    async def test_room_recalls_only_live_same_speaker_facts(self):
        from xagent.components.memory import NoteStore, Note, RelationshipCard, RelationshipStore
        from xagent.core.context.room import room_profile

        store = RelationshipStore(str(self.storage.path.parent / "relationships"))
        notes = NoteStore(str(self.storage.path.parent / "notes"))
        meta = {"event_namespace": "feishu:app", "room_scoped": True}
        room = dict(channel="feishu", room_name="r", metadata=meta)
        await self.say("original", **room)
        await self.say("private", channel="feishu", metadata={"event_namespace": "feishu:app"})
        await self.say("other room", **dict(room, room_name="s"))
        await self.say("other app", **dict(room, metadata=dict(meta, event_namespace="feishu:other")))
        await self.say("someone else", "b", **room)
        await self.say("excluded", **dict(room, metadata=dict(meta, memory_policy="never")))
        current = await self.say("SQLite", **room)
        claims = {"known fact": [1], "mixed": [1, 2], "elsewhere": [3], "wrong app": [4],
                  "other speaker": [5], "never": [6], "missing": [999]}
        await store.write_card(RelationshipCard(key="feishu:app:a", body="Private impression"))
        await notes.create(Note(id="", title="private title", keys=("SQLite",),
                                body="\n\n".join(claims), source={"claims": claims}))
        profile = await room_profile(current, store, storage=self.storage, notes=notes, recent=[])
        self.assertEqual(profile.pop("private_background")[0]["impression"], "Private impression")
        self.assertEqual(profile, {"remembered_in_this_room": ["known fact"]})
        await self.storage.clear_messages()
        profile = await room_profile(current, store, storage=self.storage, notes=notes, recent=[])
        self.assertNotIn("remembered_in_this_room", profile)

    async def test_proactive_receipt_checked_before_delivery(self):
        from unittest.mock import AsyncMock
        from datetime import datetime
        from types import SimpleNamespace
        from xagent.core.runtime.subconscious import ContactEntry, SubconsciousDelivery, SubconsciousLoop
        await self.say("private")
        loop = SubconsciousLoop.__new__(SubconsciousLoop)
        loop._source_ids = {1}
        loop._agent = SimpleNamespace(message_storage=self.storage)
        loop._deliver_with_retries = AsyncMock()
        for user, expected in [("b", "restricted"), ("a", "sent")]:
            recipient = ContactEntry("web", user, {}, "")
            delivery = SubconsciousDelivery("hello", recipient, datetime.now())
            self.assertEqual(await loop._deliver_once(delivery, 1, 1), expected)
        loop._deliver_with_retries.assert_awaited_once()

    async def test_current_correction_and_historical_read(self):
        from datetime import datetime
        from xagent.schemas import Message, RoleType
        for year, text in [(2023, "我住在深圳"), (2024, "我已经搬到杭州了"), (2025, "我住在北京吗？")]:
            await self.storage.add_messages(Message(content=text, role=RoleType.USER, channel="web",
                sender_id="a", timestamp=datetime(year, 1, 2).timestamp()))
        await self.say("我住在上海", "b")
        current = await self.say("我现在住在哪里？")
        req = ContextRequest(self.handler, current, "a")
        text, stats = await recall(req, [current])
        self.assertIn("2024-01-02", text)
        self.assertIn("杭州", text)
        self.assertNotIn("深圳", text)
        self.assertNotIn("北京", text)
        evidence = await self.history(current, ["住在", "搬到"])
        self.assertIn("杭州", evidence)
        self.assertIn("深圳", evidence)
        self.assertNotIn("上海", evidence)
        current.content = "2023年我住在哪里？"
        text, _ = await recall(req, [current])
        self.assertIn("深圳", text)
        self.assertNotIn("杭州", text)

    async def test_mixed_private_turn_keeps_gap_until_summary_is_refreshed(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from xagent.core.context.builder import ContextBuilder
        from xagent.core.working_context import WorkingContextCompactor, WorkingContextState, WorkingContextStore
        from xagent.core.tooling.manager import ToolManager

        await self.say("covered-original")
        store = WorkingContextStore(self.storage.path.parent / ".working_context.json")
        store.write(WorkingContextState(summary="earlier-summary", covers_through_cursor=1))
        summarizer = SimpleNamespace(summarize=AsyncMock(return_value="refreshed-summary"))
        compactor = WorkingContextCompactor(store=store, message_storage=self.storage,
                                            summarizer=summarizer, hot_window=12)
        gap = [f"uncovered-{i:02d}" for i in range(11)]
        for text in gap:
            await self.say(text, "b", "voice")
        await self.say("room-detail", "c", "feishu", room_name="eng",
                       metadata={"event_namespace": "feishu:app", "sender_name": "Lin"})
        for i in range(10):
            await self.say(f"recent-{i}")
        current = await self.say("continue", channel="weixin")
        builder = ContextBuilder(
            AsyncMock(return_value=""), AsyncMock(return_value=""), lambda: "",
            compactor.view_for_turn, lambda names: "",
            SimpleNamespace(get_recent_context=AsyncMock(return_value="daily-entry")), 12, False,
            ToolManager(), None, 1024, ())
        first = str((await builder.build(ContextRequest(self.handler, current, "a")))[-1])
        await compactor.wait_for_refresh()
        for value in [*gap, "earlier-summary", "room-detail", "[speaker=b]", "[channel=voice]",
                      "[speaker=Lin(c)]", "[namespace=feishu:app]", "[room=eng]"]:
            self.assertIn(value, first)
        self.assertNotIn("covered-original", first)
        self.assertEqual(store.read().covers_through_cursor, 12)
        self.assertEqual([r["content"] for r in summarizer.summarize.await_args.kwargs["records"]], gap)

        dm = await self.say("next", channel="feishu", metadata={
            "event_namespace": "feishu:app", "room_history_namespace": "app"})
        second = str((await builder.build(ContextRequest(self.handler, dm, "a")))[-1])
        await compactor.wait_for_refresh()
        self.assertIn("refreshed-summary", second)
        self.assertNotIn("uncovered-", second)
        self.assertIn("room-detail", second)
        self.assertIn("continue", second)

    async def test_private_card_follows_speaker_and_explicit_binding(self):
        from xagent.components.memory import RelationshipCard, RelationshipStore
        from xagent.core.agent import Agent
        from xagent.core.context.audience import memory_scope
        from xagent.core.experience import participant
        from xagent.core.handlers.memory import MemoryHandler
        from xagent.interfaces.web.proxy import _chat_kwargs
        from types import SimpleNamespace
        store = RelationshipStore(str(self.storage.path.parent / "people"))
        handler = SimpleNamespace(relationship_store=store)
        handler.get_relationship_context = MemoryHandler.get_relationship_context.__get__(handler)
        agent = SimpleNamespace(memory_handler=handler)

        async def render(msg):
            with memory_scope(msg, self.storage, store):
                return await Agent._relationship_context_for_turn(agent)

        local = _chat_kwargs({"user_id": "a", "user_message": "hi"})
        with self.assertRaises(ValueError):
            _chat_kwargs({"user_id": "a", "user_message": "hi", "extra_message_metadata": {"identity_verified": True}})
        for channel in ("web", "weixin", "cli", "voice", "api", "feishu"):
            meta = {"event_namespace": "feishu:one"} if channel == "feishu" else {}
            if channel == "api":
                meta = local["extra_message_metadata"]
            msg = await self.say("hi", channel=channel, metadata=meta)
            key = participant(msg)["key"]
            await store.write_card(RelationshipCard(key=key, body="private-" + channel))
            self.assertIn("private-" + channel, await render(msg))
            self.assertFalse(await render(msg.model_copy(update={"sender_id": "b"})))
            self.assertFalse(await render(msg.model_copy(update={"room_name": "group"})))
            if channel in ("feishu", "api"):
                self.assertFalse(await render(msg.model_copy(update={"metadata": {}})))
        self.assertEqual(key, "feishu:one:a")
        self.assertFalse(await render(msg.model_copy(update={"metadata": {"event_namespace": "feishu:two"}})))
        store.bindings = {"voice:b": "weixin:a"}
        self.assertIn("private-weixin", await render(await self.say("hi", "b", "voice")))
        self.assertFalse(await render(await self.say("hi", "b", "web")))

    async def test_weixin_direct_card_is_scoped_to_exact_sender(self):
        from unittest.mock import AsyncMock
        from xagent.components.memory import RelationshipCard
        from xagent.core.context.audience import MemoryScope, active_scope, memory_scope
        current = await self.say("我是谁", channel="weixin")
        card = RelationshipCard(key="weixin:a", body="A private impression.")
        other = RelationshipCard(key="weixin:b", body="other speaker")
        storage = AsyncMock()
        report = {}
        with memory_scope(current, storage, None, report=report):
            scope = active_scope.get()
            self.assertEqual(await scope.cards([other, card]), [card])
            self.assertEqual(await scope.cards([other]), [])
        self.assertEqual(report, {"direct_card_chars": len(card.body)})
        storage.evidence_by_ids.assert_not_called()
        for change in [{"room_name": "room"}, {"metadata": {"memory_policy": "never"}},
                       {"metadata": {"room_scoped": True}}]:
            with memory_scope(current.model_copy(update=change), storage, None):
                self.assertFalse(await active_scope.get().cards([card]))
        alias = current.model_copy(update={"channel": "web"})
        self.assertFalse(await MemoryScope(self.storage, [current, alias]).cards([
            RelationshipCard(key="web:a", body="uncited alias")]))

    async def test_group_card_uses_only_this_room_and_speaker(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from xagent.components.memory import RelationshipCard, RelationshipStore
        from xagent.core.context.builder import ContextBuilder
        from xagent.core.context.room import room_profile
        from xagent.core.tooling.manager import ToolManager
        from xagent.schemas import Message
        store = RelationshipStore(str(self.storage.path.parent / "relationships"))
        store.bindings = {"feishu:app:a": "weixin:primary"}
        await store.write_card(RelationshipCard(key="weixin:primary", display_name="private-name",
                                                 body="private-card"))
        shared = store.root / "room_profiles.json"
        shared.write_text(json.dumps({"feishu:app": {
            "r": {"weixin:primary": ["project lead"], "feishu:app:b": ["other-role"]},
            "r/thread": {"weixin:primary": ["thread-only"]}},
            "feishu:other": {"r": {"weixin:primary": ["other-app-role"]}}}))
        for i, (app, room, sender, body) in enumerate([
            ("app", "r", "a", "room quote"), ("app", "r/thread", "a", "thread quote"),
            ("app", "r", "b", "other member"), ("other", "r", "a", "wrong app"),
            ("app", "r", "a", "never")]):
            await self.storage.record_room_message(f"{app}:{i}", Message(
                channel="feishu", sender_id=sender, room_name=room, content=body,
                metadata={"memory_policy": "never"} if body == "never" else {}))
        await self.say("private history", channel="feishu", metadata={"event_namespace": "feishu:app"})
        meta = {"room_scoped": True, "event_namespace": "feishu:app", "sender_name": "Lin",
                "event_id": "feishu:app:current"}
        current = await self.say("who am I", channel="feishu", room_name="r", metadata=meta)
        report = {}
        private = AsyncMock(side_effect=AssertionError("private context accessed"))
        builder = ContextBuilder(private, private, lambda: "", private, lambda names: "",
                                 SimpleNamespace(relationship_store=store, get_recent_context=private),
                                 12, False, ToolManager(), None, 1024, ())
        request = ContextRequest(self.handler, current, "a", metrics=report)
        output = str((await builder.build(request))[-1])
        for expected in ("Lin", "project lead", "room quote", "private_background", "private-card"):
            self.assertIn(expected, output)
        for hidden in ("private history", "other-role", "thread-only", "thread quote", "other member",
                       "other-app-role", "wrong app", "weixin:primary", "never"):
            self.assertNotIn(hidden, output)
        self.assertTrue(report["room_card"])
        self.assertGreater(report["layers"]["relationship_context"], 0)
        self.assertNotIn("Lin", str(report))
        self.assertNotIn("project lead", str(report))
        for change in [{"sender_id": ""}, {"metadata": {}}, {"metadata": dict(meta, memory_policy="never")},
                       {"metadata": dict(meta, inbox_kind="scheduled_turn")}]:
            self.assertFalse(await room_profile(current.model_copy(update=change), store, storage=self.storage))
        shared.unlink()
        self.assertNotIn("project lead", str((await builder.build(request))[-1]))
        self.assertNotIn("room quote", str((await builder.build(ContextRequest(self.handler, current, "b")))[-1]))
