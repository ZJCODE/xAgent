import unittest

from xagent.core.context.budget import Budget, ContextOverflow, estimate, fit


class BudgetTests(unittest.TestCase):
    def test_reserved_output(self):
        self.assertEqual(Budget(100, 100, 5).available("test", 20), 73)
        self.assertEqual(estimate({"type": "image_url", "url": "x" * 500000}), 1536)

    def test_drop_complete_layers_and_history(self):
        def render(history, **parts):
            return history + list(parts.values())

        result, stats = fit(render, ["x" * 100, "now"], {"memory_context": "y" * 100}, "now", 12)
        self.assertEqual(result, ["now", ""])
        self.assertEqual(stats["dropped"], ["memory_context", "history"])
        with self.assertRaises(ContextOverflow):
            fit(render, ["now"], {}, "now", 1)


import tempfile
from pathlib import Path
from xagent.components.message.sqlite_messages import MessageStorage
from xagent.core.context.models import ContextRequest
from xagent.core.context.retrieval import recall
from xagent.core.handlers.message import MessageHandler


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
        req = ContextRequest(self.handler, current, "a")
        text, _ = await recall(req, [current])
        self.assertIn("创业 &lt;secret&gt;", text)
        self.assertNotIn("wrong", text)
        self.assertFalse((await recall(req, [old, current]))[0])
        current.room_name = "r"
        self.assertFalse((await recall(req, []))[0])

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
        self.assertIn("机器人", (await recall(request, [current]))[0])
        await self.storage.clear_messages()
        self.assertFalse((await recall(request, []))[0])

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
        from unittest.mock import patch
        from xagent.core.context.sharing import RoomMemoryGuard, MEMORY_TOOLS
        from xagent.core.tooling.guards import ToolCallContext, ToolDecision
        with patch.dict("os.environ", XAGENT_CONTEXT_MODE="dynamic"):
            for name in MEMORY_TOOLS:
                ctx = ToolCallContext(name, {"user_id": "a"}, room_name="r")
                self.assertEqual((await RoomMemoryGuard().pre_execute(ctx)).decision, ToolDecision.DENY)

    async def test_builder_shadow_and_dynamic(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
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
            ToolManager(), None, 1024, {})
        self.handler.get_recent_messages = AsyncMock(return_value=[current])
        with patch.dict("os.environ", XAGENT_CONTEXT_MODE="legacy"):
            legacy = await builder.build(request)
        with patch.dict("os.environ", XAGENT_CONTEXT_MODE="shadow"):
            self.assertEqual(legacy, await builder.build(request))
        with patch.dict("os.environ", XAGENT_CONTEXT_MODE="dynamic"):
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
