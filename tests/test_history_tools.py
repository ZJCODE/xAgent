"""Exercise real stores through the same per-turn scope as the Agent."""
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from xagent.components.memory import MarkdownMemory, Note, NoteStore, RelationshipCard, RelationshipStore
from xagent.components.message import MessageStorage
from xagent.core.context.audience import memory_scope
from xagent.core.context.room import room_profile
from xagent.core.context.sharing import RoomMemoryGuard
from xagent.core.handlers.message import MessageHandler
from xagent.core.tooling.guards import ToolCallContext, ToolDecision, WorkspaceShellGuard
from xagent.schemas import Message, RoleType
from xagent.core.memory_access import MemoryAccess
from xagent.tools.memory_tool import create_read_memory_tool, create_search_memory_tool


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.memory = MarkdownMemory(str(self.root / "memory"))
        self.people = RelationshipStore(str(self.memory.root / "relationships"))
        self.notes = NoteStore(str(self.memory.root / "notes"))
        self.storage = MessageStorage(str(self.root / "messages.sqlite3"))
        self.handler = MessageHandler(self.storage)
        access = MemoryAccess(self.memory, self.storage, self.notes, self.people)
        self.read = create_read_memory_tool(access)
        self.search = create_search_memory_tool(access)
        self.direct = Message(content="now", sender_id="a", channel="feishu",
                              metadata={"event_namespace": "feishu:app"}, timestamp=datetime(2026, 3, 2).timestamp())
        self.room = self.direct.model_copy(update={"room_name": "r", "content": "今天小林来吗",
            "metadata": {**self.direct.metadata, "room_scoped": True}})

    def scope(self, event):
        return memory_scope(event, self.storage, self.people)

    async def test_calendar_and_pages(self):
        for day in (27, 28):
            await self.memory.append_daily(f"day{day}", date(2026, 2, day))
        for path, body in [(self.memory.weekly_path(date(2026, 2, 23), date(2026, 3, 1)), "week"),
                           (self.memory.monthly_path(2026, 2), "month"),
                           (self.memory.yearly_path(2026), "year")]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        with self.scope(self.direct):
            first = await self.read("diary:2026-02-01 to 2026-02-28", limit=1)
            self.assertIn("day28", str(first["results"]))
            next_page = await self.read("diary:2026-02-01 to 2026-02-28", cursor=first["next_cursor"])
            self.assertIn("day27", str(next_page["results"]))
            self.assertIsNone(next_page["next_cursor"])
            self.assertIn("week", str((await self.read("diary:2026-W09"))["results"]))
            self.assertIn("year", str((await self.read("diary:2026"))["results"]))
            result = await self.read("diary:2026-02")
            self.assertIn("month", str(result["results"]))
            self.assertNotIn("day28", str(result["results"]))
            self.assertNotIn(str(self.root), str(result))
            self.assertFalse((await self.read("diary:2026-02-29"))["results"])
            self.assertFalse((await self.search(date="2026 to 2024"))["results"])
            self.assertFalse((await self.search(source="../notes"))["results"])

    async def test_oversized_entry_continues_and_symlink_is_ignored(self):
        await self.memory.append_daily("开头" + "中" * 8000 + "结尾", date(2026, 2, 1))
        secret = self.root / "hidden"
        secret.write_text("forbidden")
        self.memory.daily_path(date(2026, 2, 2)).symlink_to(secret)
        first = await self.read("diary:recent")
        self.assertLessEqual(sum(len(row["text"]) for row in first["results"]), 6000)
        self.assertIn("开头", str(first["results"]))
        self.assertNotIn("forbidden", str(first["results"]))
        second = await self.read("diary:recent", cursor=first["next_cursor"])
        self.assertIn("结尾", str(second["results"]))
        self.assertIsNone(second["next_cursor"])

    async def seed(self):
        for who, body in (("a", "spring first"), ("b", "spring second"), ("c", "spring third")):
            msg = self.direct.model_copy(update={"content": body, "sender_id": who,
                "timestamp": datetime(2026, 2, 28, 23, 59, 59, 900000).timestamp()})
            await self.storage.add_messages(msg)
            await self.storage.add_messages(msg.model_copy(update={"role": RoleType.ASSISTANT,
                "sender_id": "bot", "recipient_id": who, "content": "reply " + body}))
        for change in ({"recipient_id": None}, {"room_name": "elsewhere"},
                       {"metadata": {"event_namespace": "feishu:other"}},
                       {"metadata": {**self.direct.metadata, "memory_policy": "never"}},
                       {"timestamp": self.direct.timestamp + 1}):
            await self.storage.add_messages(msg.model_copy(update={
                "role": RoleType.ASSISTANT, "sender_id": "bot", "recipient_id": "a",
                "content": "spring forbidden", **change}))

    async def test_private_recall_and_source_filters(self):
        await self.seed()
        await self.memory.append_daily("spring diary", date(2026, 2, 28))
        await self.notes.create(Note(id="", title="spring", body="spring allowed\n\nspring hidden",
                                     source={"claims": {"spring allowed": [1], "spring hidden": [3]}}))
        with self.scope(self.direct):
            text = str((await self.search(["spring"]))["results"])
            for expected in ("reply spring first", "messages:1", "[to=a]", "spring diary", "spring allowed"):
                self.assertIn(expected, text)
            for hidden in ("second", "third", "forbidden", "spring hidden"):
                self.assertNotIn(hidden, text)
            page = await self.search(source="messages", date="2026-02-28", limit=1)
            self.assertIn("reply spring first", str(page["results"]))
            page = await self.search(source="messages", date="2026-02-28", cursor=page["next_cursor"])
            self.assertNotIn("reply", str(page["results"]))
            self.assertIn("spring first", str(page["results"]))
            self.assertFalse((await self.search(source="messages", date="2026-02-27"))["results"])
            self.assertFalse((await self.search(["spring"], person="b"))["results"])
        with self.scope(self.direct.model_copy(update={"metadata": {"memory_policy": "never"}})):
            self.assertFalse((await self.read("diary:recent"))["results"])
            self.assertFalse((await self.search(["spring"]))["results"])

    async def test_room_uses_speaker_and_only_unambiguous_mentioned_person(self):
        await self.seed()
        for key, name in (("a", "Jun"), ("b", "小林"), ("c", "小齐")):
            await self.people.write_card(RelationshipCard(
                key="feishu:app:" + key, display_name=name, body="portrait-" + key))
        profile = await room_profile(self.room, self.people)
        self.assertEqual([p["impression"] for p in profile["private_background"]], ["portrait-a", "portrait-b"])
        ctx = ToolCallContext("search_memory", {}, channel="feishu", room_name="r", user_id="a")
        with self.scope(self.room):
            self.assertEqual((await RoomMemoryGuard().pre_execute(ctx)).decision, ToolDecision.ALLOW)
            result = str((await self.search(["spring"]))["results"])
            self.assertIn("reply spring first", result)
            self.assertIn("reply spring second", result)
            by_name = str((await self.search(person="小林"))["results"])
            self.assertIn("reply spring second", by_name)
            self.assertNotIn("first", by_name)
            self.assertNotIn("third", result)
            self.assertNotIn("forbidden", result)
            self.assertFalse((await self.search(["spring"], person="c"))["results"])
            self.assertFalse((await self.read("diary:recent"))["results"])
            self.assertFalse((await self.search(source="notes"))["results"])
        await self.people.write_card(RelationshipCard(key="feishu:app:c", display_name="小林", body="other"))
        self.assertEqual(len((await room_profile(self.room, self.people))["private_background"]), 1)
        with self.scope(self.room):
            self.assertNotIn("second", str((await self.search(["spring"]))["results"]))

    async def test_wrong_application_and_unknown_room_identity(self):
        await self.people.write_card(RelationshipCard(key="feishu:other:b", display_name="小林", body="wrong app"))
        self.assertNotIn("wrong app", str(await room_profile(self.room, self.people)))
        for event in (self.room.model_copy(update={"metadata": {}}),
                      self.room.model_copy(update={"sender_id": "unknown"}),
                      self.room.model_copy(update={"metadata": {**self.room.metadata, "memory_policy": "never"}})):
            with self.scope(event):
                self.assertFalse((await self.search(["spring"]))["results"])
                self.assertFalse(await room_profile(event, self.people))

    async def test_redaction_precedes_page_splitting(self):
        await self.memory.append_daily("a" * 5872 + " 密码是" + "x" * 140 + "。结束")
        with self.scope(self.direct):
            page = await self.read("diary:recent")
            self.assertNotIn("xxxx", str(page["results"]))
            self.assertIn("结束", str(page["results"]))
            self.assertIsNone(page["next_cursor"])

    async def test_shell_redirects_storage_probes_only(self):
        guard = WorkspaceShellGuard(self.root / "workspace")
        for command in (f"ls -dt {self.root}/*memory* {self.root}/journal* 2>/dev/null",
                        f'find {self.root} -maxdepth 2 -name "*memor*" | head',
                        "cat ../messages/messages.sqlite3", "ls ../memory/daily | tail"):
            result = await guard.pre_execute(ToolCallContext("run_command", {"command": command}))
            self.assertEqual(result.decision, ToolDecision.DENY)
            self.assertIn("search_memory", result.reason)
        result = await guard.pre_execute(ToolCallContext("run_command", {"command": "cat ./memory.py"}))
        self.assertEqual(result.decision, ToolDecision.ALLOW)

    async def test_tool_contract_and_message_window(self):
        for tool, params in ((self.search, "query source person date limit cursor"),
                             (self.read, "ref limit cursor")):
            self.assertEqual(tool.retry_safety, "read_only")
            self.assertEqual(set(tool.tool_spec["function"]["parameters"]["properties"]), set(params.split()))
        await self.seed()
        with self.scope(self.direct):
            hit = (await self.search(["first"], source="messages"))["results"][0]
            first = await self.read(hit["ref"], limit=1)
            self.assertEqual(first["results"][0]["ref"], "messages:2")
            rest = await self.read(hit["ref"], cursor=first["next_cursor"])
            self.assertEqual([r["ref"] for r in rest["results"]], ["messages:1"])
            self.assertIsNone(rest["next_cursor"])
            for ref in ("messages:3", "messages:7", "messages:-1", "messages:9999999999999999999"):
                self.assertEqual((await self.read(ref))["status"], "not_found")
            self.assertEqual((await self.read(hit["ref"], cursor=-1))["status"], "unavailable")
            self.assertEqual((await self.search(date="2025 to "))["status"], "unavailable")
            self.assertEqual((await self.read("diary: 2025-14"))["status"], "unavailable")

    async def test_diary_passage_reference_survives_append_but_not_rewrite(self):
        day = date(2026, 2, 28)
        await self.memory.append_daily("orchard", day)
        with self.scope(self.direct):
            ref = (await self.search(["orchard"], source="diary"))["results"][0]["ref"]
            self.assertTrue(ref.startswith("diary:2026-02-28#"))
            path = self.memory.daily_path(day)
            path.write_text(path.read_text() + "\n\n## 09:00\nelsewhere")
            self.assertNotIn("elsewhere", str(await self.read(ref)))
            self.assertIn("orchard", str(await self.read(ref)))
            path.write_text("## 08:00\nreplacement")
            self.assertEqual((await self.read(ref))["status"], "not_found")

    async def test_room_qualified_passage_and_portrait_rechecked_on_open(self):
        await self.seed()
        await self.people.write_card(RelationshipCard(key="feishu:app:b", display_name="小林", body="portrait-b"))
        await self.memory.append_daily("记得 spring second。\n\nunrelated secret", date(2026, 2, 28))
        with self.scope(self.room):
            person = (await self.search(person="小林", source="relationships"))["results"][0]["ref"]
            self.assertEqual((await self.read(person))["results"][0]["text"], "portrait-b")
            quote = (await self.search(["spring"], source="diary"))["results"][0]
            self.assertEqual(quote["ref"], "diary:2026-02-28#messages:3")
            self.assertNotIn("unrelated", quote["text"])
            self.assertEqual((await self.read(quote["ref"]))["results"], [quote])
        with self.scope(self.room.model_copy(update={"content": "你好"})):
            for ref in (person, quote["ref"], "messages:3"):
                self.assertEqual((await self.read(ref))["status"], "not_found")

    async def test_room_note_and_message_share_live_evidence(self):
        for name in ("r", "another"):
            await self.storage.add_messages(self.room.model_copy(update={
                "room_name": name, "content": "orchard " + name, "timestamp": self.room.timestamp - 1}))
        claim = "orchard 密码是sensitive"
        note = await self.notes.create(Note(id="", title="orchard", body=claim + "\n\nother orchard",
                                           source={"claims": {claim: [1], "other orchard": [2]}}))
        with self.scope(self.room):
            rows = (await self.search(["orchard"]))["results"]
            self.assertEqual({r["ref"] for r in rows}, {"messages:1", "notes:" + note.id})
            opened = await self.read("notes:" + note.id)
            self.assertEqual(opened["evidence_refs"], ["messages:1"])
            for text in ("sensitive", "other orchard"):
                self.assertNotIn(text, str(opened))
            self.assertEqual((await self.read("messages:1"))["results"][0]["text"], "orchard r")
            self.assertEqual((await self.read("messages:2"))["status"], "not_found")
            with self.storage._connect() as db:
                db.execute("DELETE FROM messages WHERE id=1")
            self.assertEqual((await self.read("notes:" + note.id))["status"], "not_found")

    async def test_short_search_page_preserves_full_message_on_demand(self):
        for i in range(7):
            await self.storage.add_messages(self.direct.model_copy(update={
                "content": "x" * 500 + f" marker-{i}", "timestamp": self.direct.timestamp - 10 + i}))
        with self.scope(self.direct):
            page = await self.search(["marker"], source="messages")
            self.assertEqual(len(page["results"]), 5)
            self.assertEqual(page["next_cursor"], 5)
            hit = page["results"][0]
            self.assertIn("marker-6", hit["text"])
            self.assertLessEqual(len(hit["text"]), 202)
            self.assertNotIn(hit["date"], hit["source"])
            self.assertIn("x" * 500, (await self.read(hit["ref"]))["results"][0]["text"])
            rest = await self.search(["marker"], source="messages", cursor=5)
            self.assertEqual(len(rest["results"]), 2)
