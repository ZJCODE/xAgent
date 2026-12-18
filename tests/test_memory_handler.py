"""Tests for MemoryHandler (count-based journaling from MessageStorage)."""

import asyncio
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from xagent.components.memory import MarkdownMemory
from xagent.core.config import AgentConfig, ReplyType
from xagent.core.handlers.memory import MemoryHandler
from xagent.core.journal import JournalLLMService
from xagent.schemas import Message, MessageType, RoleType

_TEST_DIARY_WRITE_BATCH = 20


class _FakeLLMService:
    """Stub that joins message content into a simple diary entry."""

    def __init__(self):
        self.summary_calls = []
        self.diary_calls = []
        self.fail_on_diary_call_number = None
        self.diary_gate = None
        self.diary_started = asyncio.Event()
        self.empty_diary = False

    async def format_diary_entry(self, messages, journal_date, existing_today=""):
        self.diary_calls.append({
            "journal_date": journal_date,
            "messages": list(messages),
            "existing_today": existing_today,
        })
        self.diary_started.set()
        if self.diary_gate is not None:
            await self.diary_gate.wait()
        if self.fail_on_diary_call_number is not None and len(self.diary_calls) >= self.fail_on_diary_call_number:
            raise RuntimeError("diary failed")
        if self.empty_diary:
            return ""
        return "\n".join(str(message.get("content", "")) for message in messages if message.get("content"))

    async def update_memory_projections(self, **kwargs):
        return {}

    async def generate_summary(self, source_content, period_type, period_label):
        self.summary_calls.append((source_content, period_type, period_label))
        return f"[Summary: {period_type} {period_label}]"


class _FakeMessageStorage:
    def __init__(self, messages=None):
        self.messages = []
        for message in messages or []:
            self.append(message)

    async def get_message_count(self):
        return len(self.messages)

    async def get_messages(self, count=20, offset=0):
        if count <= 0:
            return []
        end = len(self.messages) - offset if offset else len(self.messages)
        start = max(0, end - count)
        return self.messages[start:end]

    async def get_latest_message_cursor(self):
        return len(self.messages)

    async def get_messages_in_cursor_range(self, start_exclusive=0, end_inclusive=None):
        start = max(0, int(start_exclusive or 0))
        end = len(self.messages) if end_inclusive is None else max(0, int(end_inclusive))
        if end <= start:
            return []
        return self.messages[start:end]

    def append(self, message: Message) -> None:
        cursor = len(self.messages) + 1
        metadata = dict(message.metadata or {})
        metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY] = cursor
        self.messages.append(message.model_copy(update={"metadata": metadata}))


class MemoryHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.memory = MarkdownMemory(self._tmpdir.name)
        self.storage = _FakeMessageStorage()
        self.llm = _FakeLLMService()
        self.handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

    async def asyncTearDown(self):
        maintenance_task = getattr(self.handler, "_maintenance_task", None)
        if maintenance_task is not None and not maintenance_task.done():
            await maintenance_task
        self._tmpdir.cleanup()

    async def test_get_recent_context_empty(self):
        ctx = await self.handler.get_recent_context()
        self.assertEqual(ctx, "")

    async def test_get_recent_context_returns_dailies(self):
        today = date.today()
        await self.memory.append_daily("Today's diary entry", target_date=today)
        ctx = await self.handler.get_recent_context(days=1)
        self.assertIn(today.isoformat(), ctx)
        self.assertIn(f"## {today.isoformat()}", ctx)
        self.assertNotIn(f"[{today.isoformat()}]", ctx)
        self.assertIn("Today's diary entry", ctx)
        self.assertNotRegex(ctx, r"(?m)^---\s*$")

    async def test_get_recent_context_respects_zero_recent_days(self):
        today = date.today()
        await self.memory.append_daily("Today's diary entry", target_date=today)
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            diary_context_days=0,
        )

        ctx = await handler.get_recent_context()
        self.assertEqual(ctx, "")

        ctx_explicit = await handler.get_recent_context(days=0)
        self.assertEqual(ctx_explicit, "")

    async def test_chat_diary_can_borrow_unused_tokens(self):
        today = date.today()
        await self.memory.append_daily("A" * 5000, target_date=today)
        await self.memory.append_daily("B" * 5000, target_date=today)
        ctx = await self.handler.get_recent_context()
        self.assertIn("A" * 5000, ctx)
        self.assertIn("B" * 5000, ctx)
        self.assertEqual(len(ctx.parts), 2)

    async def test_get_recent_context_trims_to_max_chars(self):
        today = date.today()
        yesterday = today - timedelta(days=1)
        await self.memory.append_daily("Y" * 5000, target_date=yesterday)
        await self.memory.append_daily("T" * 5000, target_date=today)
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            diary_context_days=2,
            recent_max_chars=6000,
        )

        ctx = await handler.get_recent_context()

        self.assertLessEqual(len(ctx), 6100)
        self.assertIn(today.isoformat(), ctx)
        self.assertIn("T" * 5000, ctx)
        self.assertNotIn("Y" * 5000, ctx)
        self.assertIn(MemoryHandler.DIARY_OMITTED_NOTICE, ctx)
        self.assertNotIn("[day truncated]", ctx)
        self.assertNotIn(f"[{today.isoformat()}]", ctx)
        self.assertNotIn(f"[{yesterday.isoformat()}]", ctx)
        self.assertNotRegex(ctx, r"(?m)^---\s*$")

    async def test_get_recent_context_trims_by_whole_entries(self):
        today = date.today()
        await self.memory.append_daily("OLD-ENTRY " + ("A" * 400), target_date=today)
        await self.memory.append_daily("NEW-ENTRY " + ("B" * 400), target_date=today)
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            diary_context_days=1,
            recent_max_chars=500,
        )

        ctx = await handler.get_recent_context()

        self.assertIn("NEW-ENTRY", ctx)
        self.assertIn("B" * 400, ctx)
        self.assertNotIn("OLD-ENTRY", ctx)
        self.assertNotIn("A" * 400, ctx)
        self.assertIn(MemoryHandler.DIARY_OMITTED_NOTICE, ctx)
        self.assertNotIn("[day truncated]", ctx)
        self.assertNotIn(f"[{today.isoformat()}]", ctx)
        self.assertNotRegex(ctx, r"(?m)^---\s*$")
        content = (
            "---\n\n"
            "## 2026-08-16 18:01\n\n"
            "first\n\n"
            "---\n\n"
            "## 2026-08-16 18:07\n\n"
            "second\n"
        )
        entries = MemoryHandler._split_diary_entries(content)
        self.assertEqual(
            entries,
            ["## 2026-08-16 18:01\n\nfirst", "## 2026-08-16 18:07\n\nsecond"],
        )
        joined = MemoryHandler._join_diary_entries(entries)
        self.assertEqual(joined, "## 2026-08-16 18:01\n\nfirst\n\n## 2026-08-16 18:07\n\nsecond")
        self.assertNotRegex(joined, r"(?m)^---\s*$")

    async def test_get_subconscious_context_includes_latest_summaries(self):
        today = date.today()
        await self.memory.append_daily("Fresh inner diary note", target_date=today)
        await self.memory.write_summary(
            self.memory.weekly_path(date(2026, 6, 1), date(2026, 6, 7)),
            "Weekly arc about unfinished work.",
        )
        await self.memory.write_summary(
            self.memory.monthly_path(2026, 6),
            "Monthly pattern about relationships.",
        )
        await self.memory.write_summary(
            self.memory.yearly_path(2026),
            "Yearly phase about long-running questions.",
        )

        ctx = await self.handler.get_subconscious_context(days=1)

        self.assertIn("Recent daily diary", ctx)
        self.assertIn("Fresh inner diary note", ctx)
        self.assertIn("Longer-range diary summaries", ctx)
        self.assertIn("Weekly arc about unfinished work", ctx)
        self.assertIn("Monthly pattern about relationships", ctx)
        self.assertIn("Yearly phase about long-running questions", ctx)

    def test_experience_record_preserves_timestamp(self):
        message = Message(
            role=RoleType.ASSISTANT,
            sender_id=None,
            content="I followed up on the task.",
            timestamp=1710000000.0,
        )

        record = message.to_experience_record()

        self.assertEqual(record["timestamp"], 1710000000.0)

    def test_experience_record_includes_channel_and_room(self):
        message = Message.create(content="hi", role=RoleType.USER, sender_id="alice")
        message.channel = "weixin"
        message.room_name = "Eng"
        message.timestamp = 1710000000.0

        record = message.to_experience_record()

        self.assertEqual(record["channel"], "weixin")
        self.assertEqual(record["room_name"], "Eng")

    async def test_schedule_experience_write_triggers_background_maintenance(self):
        message = Message(
            role=RoleType.USER,
            sender_id="alice",
            content="write the diary anyway",
            timestamp=1710000000.0,
        )
        self.storage.append(message)
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=1,
        )

        handler.schedule_experience_write([message])
        self.assertIsNotNone(handler._maintenance_task)
        await handler._maintenance_task

        target_day = date.fromtimestamp(1710000000.0)
        day_text = await self.memory.read_file(self.memory.daily_path(target_day))
        self.assertIn("write the diary anyway", day_text)

    async def test_schedule_experience_write_ignores_routine_context_events(self):
        routine_event = Message(
            role=RoleType.ENVIRONMENT,
            type=MessageType.CONTEXT_EVENT,
            sender_id=None,
            content="heartbeat tick",
            timestamp=1710000000.0,
            metadata={"event_type": "heartbeat", "source": "runtime"},
        )
        self.storage.append(routine_event)

        self.handler.schedule_experience_write([routine_event])

        self.assertIsNone(self.handler._maintenance_task)

    async def test_run_maintenance_skips_when_cursor_gap_below_threshold(self):
        self.storage.append(Message(
            role=RoleType.USER,
            sender_id="alice",
            content="recent note",
            timestamp=datetime.now().timestamp(),
        ))
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        # Cursor gap is 1 (last_processed=0, latest=1), below threshold of 14 → no write
        wrote = await handler.run_maintenance(force=False)

        self.assertFalse(wrote)
        self.assertEqual(self.llm.diary_calls, [])

    async def test_run_maintenance_writes_when_cursor_gap_meets_threshold(self):
        # Add 20 messages so cursor gap = 20 >= threshold (diary_write_batch - window_overlap = 14)
        for i in range(20):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content="quiet reflection note" if i == 0 else f"filler {i}",
                timestamp=1710000000.0 + i,
            ))
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=False)

        self.assertTrue(wrote)
        self.assertEqual(len(self.llm.diary_calls), 1)
        diary_contents = [m["content"] for m in self.llm.diary_calls[0]["messages"]]
        self.assertIn("quiet reflection note", diary_contents)

    async def test_run_maintenance_filters_routine_events_from_compression(self):
        # Add enough filler messages to clear the cursor-gap threshold (14).
        filler_messages = [
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"filler {i}",
                timestamp=1710000000.0 + i,
            )
            for i in range(14)
        ]
        storage = _FakeMessageStorage([
            *filler_messages,
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content="older reflection",
                timestamp=1710000014.0,
            ),
            Message(
                role=RoleType.ENVIRONMENT,
                type=MessageType.CONTEXT_EVENT,
                sender_id=None,
                content="heartbeat tick",
                timestamp=1710000015.0,
                metadata={"event_type": "heartbeat", "source": "runtime"},
            ),
        ])
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=False)

        self.assertTrue(wrote)
        diary_contents = [m["content"] for m in self.llm.diary_calls[0]["messages"]]
        self.assertIn("older reflection", diary_contents)
        self.assertNotIn("heartbeat tick", diary_contents)

    async def test_run_maintenance_compresses_last_journal_batch_messages(self):
        stored_messages = [
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index}",
                timestamp=1710000000 + index,
            )
            for index in range(4)
        ]
        storage = _FakeMessageStorage(stored_messages)
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertTrue(wrote)
        self.assertEqual(len(self.llm.diary_calls), 1)
        self.assertEqual(
            [message["content"] for message in self.llm.diary_calls[0]["messages"]],
            ["entry 0", "entry 1", "entry 2", "entry 3"],
        )
        self.assertEqual(handler._last_processed_message_id, 4)

    async def test_run_maintenance_skips_non_memory_worthy_events_and_advances_checkpoint(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.ENVIRONMENT,
                type=MessageType.CONTEXT_EVENT,
                sender_id=None,
                content="heartbeat tick",
                timestamp=1710000000.0,
                metadata={"event_type": "heartbeat", "source": "runtime"},
            )
        ])
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertFalse(wrote)
        self.assertEqual(handler._last_processed_message_id, 1)
        self.assertEqual(self.llm.diary_calls, [])
        self.assertTrue(Path(self.memory.root / ".journal_cursor").exists())

    async def test_run_maintenance_does_not_advance_checkpoint_when_diary_write_fails(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content="fragile memory",
                timestamp=1710000000.0,
            )
        ])
        llm = _FakeLLMService()
        llm.fail_on_diary_call_number = 1
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertFalse(wrote)
        self.assertEqual(handler._last_processed_message_id, 0)
        self.assertFalse(Path(self.memory.root / ".journal_cursor").exists())

    async def test_run_maintenance_retries_full_window_after_partial_batch_failure(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index} " + ("x" * 80),
                timestamp=1712000000 + index,
            )
            for index in range(2)
        ])
        failing_llm = _FakeLLMService()
        failing_llm.fail_on_diary_call_number = 2
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=failing_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            max_journal_source_chars=150,
        )

        first_wrote = await handler.run_maintenance(force=True)

        target_day = date.fromtimestamp(1712000000)
        self.assertFalse(first_wrote)
        self.assertEqual(handler._last_processed_message_id, 0)
        self.assertFalse(self.memory.daily_path(target_day).exists())
        self.assertFalse(handler._journal_commits.path.exists())
        self.assertIn("entry 0", failing_llm.diary_calls[1]["existing_today"])

        retry_llm = _FakeLLMService()
        retry_handler = MemoryHandler(
            memory=self.memory,
            llm_service=retry_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            max_journal_source_chars=150,
        )

        second_wrote = await retry_handler.run_maintenance(force=True)

        self.assertTrue(second_wrote)
        self.assertEqual(len(retry_llm.diary_calls), 2)
        day_text = await self.memory.read_file(self.memory.daily_path(target_day))
        self.assertEqual(day_text.count("entry 0"), 1)
        self.assertEqual(day_text.count("entry 1"), 1)
        self.assertEqual(day_text.count("## "), 1)

    async def test_run_maintenance_reads_plain_int_cursor(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index}",
                timestamp=1712500000 + index,
            )
            for index in range(4)
        ])
        state_path = self.memory.root / ".journal_cursor"
        state_path.write_text("2", encoding="utf-8")
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertTrue(wrote)
        self.assertEqual(
            [message["content"] for message in self.llm.diary_calls[0]["messages"]],
            ["entry 0", "entry 1", "entry 2", "entry 3"],
        )
        self.assertEqual(state_path.read_text(encoding="utf-8").strip(), "4")

    async def test_run_maintenance_splits_oversized_period_by_source_budget(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index} " + ("x" * 80),
                timestamp=1711000000 + index,
            )
            for index in range(3)
        ])
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
            max_journal_source_chars=150,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertTrue(wrote)
        self.assertEqual(len(self.llm.diary_calls), 3)
        self.assertEqual(
            [call["messages"][0]["content"] for call in self.llm.diary_calls],
            [f"entry {index} " + ("x" * 80) for index in range(3)],
        )
        target_day = date.fromtimestamp(1711000000)
        day_text = await self.memory.read_file(self.memory.daily_path(target_day))
        self.assertEqual(day_text.count("## "), 1)
        for index in range(3):
            self.assertEqual(day_text.count(f"entry {index}"), 1)
        self.assertIn("entry 0", self.llm.diary_calls[1]["existing_today"])
        self.assertIn("entry 1", self.llm.diary_calls[2]["existing_today"])

    async def test_explicit_skip_commits_cursor_without_replaying_after_restart(self):
        self.storage.append(Message(
            role=RoleType.ENVIRONMENT,
            type=MessageType.CONTEXT_EVENT,
            content="The same scene remains unchanged.",
            metadata={"event_type": "scene.observation"},
        ))
        service = JournalLLMService(client=object())
        service._model_client = AsyncMock()
        service._model_client.call.return_value = (ReplyType.SIMPLE_REPLY, "<NO_ENTRY>")
        self.handler.llm_service = service

        self.assertTrue(await self.handler.run_maintenance(force=True))
        self.assertEqual(self.handler._last_processed_message_id, 1)
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        restarted = MemoryHandler(
            memory=self.memory, llm_service=service, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        self.assertFalse(await restarted.run_maintenance(force=True))
        self.assertEqual(service._model_client.call.await_count, 1)

    async def test_writer_sees_only_setup_and_outcome_of_long_legacy_entries(self):
        entry = "## 2026-05-17 12:00\n\n开始" + "安装步骤" * 100 + "中间细节" + "测试记录" * 100 + "最终结果"
        handler = MemoryHandler(
            memory=self.memory, llm_service=self.llm, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        reflection = "## 2026-05-17 11:00\n\n" + "前文" * 90 + "我答应了。" + "后文" * 90
        context = handler._existing_diary_context(reflection + "\n\n" + entry)
        self.assertIn(reflection, context)
        self.assertIn("开始", context)
        self.assertIn("最终结果", context)
        self.assertNotIn("中间细节", context)

    async def test_same_day_repeats_skip_whole_entries_but_keep_changes_and_progress(self):
        await self.memory.append_daily("约好周五见。")
        for text in ("约好周五见。", "改到周六了。", "改到周六了。", "改到周六了。地点还没定。", "约好周五见。"):
            self.storage.append(Message(role=RoleType.USER, sender_id="alice", content=text))
        handler = MemoryHandler(
            memory=self.memory, llm_service=_FakeLLMService(), message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH, max_journal_source_chars=150,
        )
        handler.projector.project_messages = AsyncMock()
        self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(handler._last_processed_message_id, 5)
        text = await self.memory.read_file(self.memory.daily_path(date.today()))
        self.assertEqual([line for line in text.splitlines() if line and not line.startswith("#")],
                         ["约好周五见。", "改到周六了。", "改到周六了。地点还没定。", "约好周五见。"])

        # A small source budget isolates already-journaled overlap in separate batches.
        handler.llm_service.diary_calls.clear()
        self.storage.append(Message(role=RoleType.USER, sender_id="alice", content="地点定在书店。"))
        self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(len(handler.llm_service.diary_calls), 1)
        self.assertEqual(handler._last_processed_message_id, 6)
        self.assertIn("地点定在书店。", await self.memory.read_file(self.memory.daily_path(date.today())))

    async def test_skipped_slices_preserve_prior_diary_and_keep_meaningful_slice(self):
        await self.memory.append_daily("Earlier important experience.")
        for content in ("Routine observation.", "An important correction.", "Routine acknowledgement."):
            self.storage.append(Message(role=RoleType.USER, sender_id="alice", content=content))
        service = JournalLLMService(client=object())
        service._model_client = AsyncMock()
        service._model_client.call.side_effect = [
            (ReplyType.SIMPLE_REPLY, "<NO_ENTRY>"),
            (ReplyType.SIMPLE_REPLY, "Alice corrected the requirement."),
            (ReplyType.SIMPLE_REPLY, "<NO_ENTRY>"),
        ]
        handler = MemoryHandler(
            memory=self.memory, llm_service=service, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH, max_journal_source_chars=150,
        )
        handler.projector.project_messages = AsyncMock()

        self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(handler._last_processed_message_id, 3)
        today_text = await self.memory.read_file(self.memory.daily_path(date.today()))
        self.assertEqual(today_text.count("## "), 2)
        self.assertEqual(today_text.count("Earlier important experience."), 1)
        self.assertEqual(today_text.count("Alice corrected the requirement."), 1)
        self.assertNotIn("<NO_ENTRY>", today_text)
        calls = service._model_client.call.await_args_list
        self.assertIn("Earlier important experience.", calls[1].kwargs["messages"][0]["content"])
        self.assertIn("Alice corrected the requirement.", calls[2].kwargs["messages"][0]["content"])

    async def test_blank_model_slice_does_not_commit_staged_diary_or_cursor(self):
        await self.memory.append_daily("Existing diary.")
        old_text = await self.memory.read_file(self.memory.daily_path(date.today()))
        for content in ("A meaningful event.", "Another event."):
            self.storage.append(Message(role=RoleType.USER, sender_id="alice", content=content))
        service = JournalLLMService(client=object())
        service._model_client = AsyncMock()
        service._model_client.call.side_effect = [
            (ReplyType.SIMPLE_REPLY, "A meaningful event happened."),
            (ReplyType.SIMPLE_REPLY, " "),
        ]
        handler = MemoryHandler(
            memory=self.memory, llm_service=service, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH, max_journal_source_chars=130,
        )
        handler.projector.project_messages = AsyncMock()

        self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(handler._last_processed_message_id, 0)
        self.assertEqual(await self.memory.read_file(self.memory.daily_path(date.today())), old_text)
        self.assertFalse(handler._journal_commits.path.exists())

    async def test_run_maintenance_reloads_checkpoint_from_disk_for_stale_handler(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index}",
                timestamp=1712600000 + index,
            )
            for index in range(2)
        ])
        first_llm = _FakeLLMService()
        first_handler = MemoryHandler(
            memory=self.memory,
            llm_service=first_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        stale_llm = _FakeLLMService()
        stale_handler = MemoryHandler(
            memory=self.memory,
            llm_service=stale_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        first_wrote = await first_handler.run_maintenance(force=True)
        second_wrote = await stale_handler.run_maintenance(force=True)

        self.assertTrue(first_wrote)
        self.assertFalse(second_wrote)
        self.assertEqual(stale_llm.diary_calls, [])

    async def test_force_maintenance_does_not_replay_overlap_without_new_messages(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"entry {index}",
                timestamp=1712650000 + index,
            )
            for index in range(8)
        ])
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        first_wrote = await handler.run_maintenance(
            force=True,
            trigger="idle",
        )
        second_wrote = await handler.run_maintenance(
            force=True,
            trigger="idle",
        )

        self.assertTrue(first_wrote)
        self.assertFalse(second_wrote)
        self.assertEqual(len(self.llm.diary_calls), 1)
        self.assertEqual(handler._last_processed_message_id, 8)

    async def test_run_maintenance_serializes_handlers_with_workspace_lock(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content="shared window",
                timestamp=1712700000.0,
            )
        ])
        blocking_llm = _FakeLLMService()
        blocking_llm.diary_gate = asyncio.Event()
        waiting_llm = _FakeLLMService()
        first_handler = MemoryHandler(
            memory=self.memory,
            llm_service=blocking_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        second_handler = MemoryHandler(
            memory=self.memory,
            llm_service=waiting_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        first_task = asyncio.create_task(first_handler.run_maintenance(force=True))
        await asyncio.wait_for(blocking_llm.diary_started.wait(), timeout=1)
        second_task = asyncio.create_task(second_handler.run_maintenance(force=True))

        await asyncio.sleep(0.05)
        self.assertFalse(second_task.done())

        blocking_llm.diary_gate.set()
        first_result, second_result = await asyncio.gather(first_task, second_task)

        self.assertTrue(first_result)
        self.assertFalse(second_result)
        self.assertEqual(len(blocking_llm.diary_calls), 1)
        self.assertEqual(waiting_llm.diary_calls, [])

    async def test_run_maintenance_recovers_checkpoint_after_restart(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"old {index}",
                timestamp=1713000000 + index,
            )
            for index in range(2)
        ])
        first_handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        first_wrote = await first_handler.run_maintenance(force=True)
        self.assertTrue(first_wrote)
        self.assertTrue(Path(self.memory.root / ".journal_cursor").exists())

        for index in range(2):
            storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"new {index}",
                timestamp=1713000100 + index,
            ))

        second_llm = _FakeLLMService()
        second_handler = MemoryHandler(
            memory=self.memory,
            llm_service=second_llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        second_wrote = await second_handler.run_maintenance(force=True)

        self.assertTrue(second_wrote)
        self.assertEqual(len(second_llm.diary_calls), 1)
        self.assertEqual(
            [message["content"] for message in second_llm.diary_calls[0]["messages"]],
            ["old 0", "old 1", "new 0", "new 1"],
        )

    async def test_cursor_gap_triggers_maintenance(self):
        # Add exactly diary_write_batch (20) messages so cursor gap = 20 >= 14
        for i in range(20):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"msg {i}",
                timestamp=1715000000.0 + i,
            ))
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        # _last_processed_message_id = 0, latest cursor = 20, unprocessed = 20 >= 14

        wrote = await handler.run_maintenance(force=False)

        self.assertTrue(wrote)
        # Checkpoint advanced after successful write
        self.assertGreater(handler._last_processed_message_id, 0)

    async def test_overlap_in_consecutive_compressions(self):
        """Verify consecutive compressions naturally overlap by reading last N."""
        for i in range(30):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"msg {i}",
                timestamp=1716000000.0 + i,
            ))
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        # First compression: cursor-range (0, 20] = msgs 0-19
        wrote1 = await handler.run_maintenance(force=False)
        self.assertTrue(wrote1)
        first_contents = [m["content"] for m in self.llm.diary_calls[0]["messages"]]
        self.assertEqual(len(first_contents), 20)

        # Add enough messages so the cursor gap reaches threshold naturally.
        # After first compression: _last_processed_message_id = 20.
        # New messages 30-43 -> latest = 44, unprocessed = 44-20 = 24 >= 16.
        for i in range(30, 44):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"msg {i}",
                timestamp=1716000000.0 + i,
            ))

        # Second compression overlaps with the first batch by the configured
        # window_overlap.
        second_llm = _FakeLLMService()
        handler.llm_service = second_llm
        wrote2 = await handler.run_maintenance(force=False)
        self.assertTrue(wrote2)
        second_contents = [m["content"] for m in second_llm.diary_calls[0]["messages"]]
        self.assertEqual(len(second_contents), 20)

        overlap = handler.window_overlap
        overlap_first = set(first_contents[-overlap:])
        overlap_second = set(second_contents[:overlap])
        self.assertEqual(overlap_first, overlap_second,
                         f"Expected overlap: {sorted(overlap_first)} vs {sorted(overlap_second)}")
        second_msgs = second_llm.diary_calls[0]["messages"]
        for message in second_msgs[:overlap]:
            self.assertTrue(message.get("already_journaled"), message)
        for message in second_msgs[overlap:]:
            self.assertFalse(bool(message.get("already_journaled")), message)
        self.assertIn("msg 0", second_llm.diary_calls[0]["existing_today"])

    async def test_second_maintenance_passes_existing_today(self):
        for i in range(20):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"first-batch-{i}",
                timestamp=1716000000.0 + i,
            ))
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=self.llm,
            message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        self.assertTrue(await handler.run_maintenance(force=False))
        self.assertEqual(self.llm.diary_calls[0]["existing_today"], "")

        for i in range(20, 40):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"second-batch-{i}",
                timestamp=1716000000.0 + i,
            ))
        second_llm = _FakeLLMService()
        handler.llm_service = second_llm
        self.assertTrue(await handler.run_maintenance(force=False))

        existing = second_llm.diary_calls[0]["existing_today"]
        self.assertIn("first-batch-0", existing)
        self.assertIn("first-batch-19", existing)

    async def test_empty_diary_slice_still_advances_checkpoint(self):
        storage = _FakeMessageStorage([
            Message(
                role=RoleType.USER,
                sender_id="alice",
                content="already covered",
                timestamp=1710000000.0,
            )
        ])
        llm = _FakeLLMService()
        llm.empty_diary = True
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=llm,
            message_storage=storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

        wrote = await handler.run_maintenance(force=True)

        self.assertTrue(wrote)
        self.assertEqual(handler._last_processed_message_id, 1)
        today_text = await self.memory.read_file(self.memory.daily_path(date.today()))
        self.assertEqual(today_text.strip(), "")

    def _handler_with_one_message(self, content="recovery experience"):
        self.storage.append(Message(role=RoleType.USER, sender_id="alice", content=content))
        return MemoryHandler(
            memory=self.memory, llm_service=self.llm, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )

    async def test_cursor_fault_preserves_committed_windows(self):
        handler = self._handler_with_one_message("unique first entry")
        for index in range(19):
            self.storage.append(Message(role=RoleType.USER, sender_id="alice", content=f"first batch {index}"))
        self.assertTrue(await handler.run_maintenance(force=True))
        self.storage.append(Message(role=RoleType.USER, sender_id="alice", content="second batch"))
        self.assertTrue(await handler.run_maintenance(force=True))
        page = self.memory.daily_path(date.today())
        original = page.read_bytes()
        receipt = handler._journal_commits.path.read_bytes()
        path = handler._state_path()
        for raw in ("invalid", "", "-1", "0", "20", "22", "1_2", None):
            with self.subTest(raw=raw):
                if raw is None:
                    path.unlink()
                else:
                    path.write_text(raw)
                self.assertFalse(await handler.run_maintenance(force=True))
                status = await handler.get_maintenance_status()
                self.assertEqual(status["cursor"], 21)
                self.assertTrue(status["needs_review"])
                self.assertEqual(page.read_bytes(), original)
                self.assertEqual(handler._journal_commits.path.read_bytes(), receipt)
        path.write_text("21")
        with patch.object(handler, "_read_state_sync", side_effect=PermissionError("denied")):
            self.assertFalse(await handler.recover_pending_commit())
        self.assertEqual(len(self.llm.diary_calls), 2)
        self.assertTrue(await handler.recover_pending_commit())
        self.assertFalse((await handler.get_maintenance_status())["needs_review"])
        self.storage.append(Message(role=RoleType.USER, sender_id="alice", content="new work"))
        self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(handler._last_processed_message_id, 22)

    async def test_restored_history_shorter_than_committed_cursor_needs_review(self):
        handler = self._handler_with_one_message()
        self.assertTrue(await handler.run_maintenance(force=True))
        restored = MemoryHandler(
            memory=self.memory, llm_service=self.llm, message_storage=_FakeMessageStorage(),
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        self.assertFalse(await restored.recover_pending_commit())
        self.assertTrue((await restored.get_maintenance_status())["needs_review"])
        self.assertFalse(await restored.run_maintenance(force=True))
        self.assertEqual(handler._read_state_sync(), 1)
        self.assertEqual(len(self.llm.diary_calls), 1)

    async def test_migration_cursor_write_failure_does_not_rebuild_history(self):
        await self.memory.append_daily("established", target_date=date.today() - timedelta(days=1))
        handler = self._handler_with_one_message()
        with patch.object(handler, "_write_state_sync", side_effect=OSError("disk full")):
            self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(self.llm.diary_calls, [])
        self.assertFalse(handler._journal_cursor_file_exists())
        await handler.run_maintenance(force=True)
        self.assertEqual(handler._read_state_sync(), 1)
        self.assertEqual(self.llm.diary_calls, [])

    async def test_cursor_write_failure_recovers_without_replaying_diary_or_model(self):
        handler = self._handler_with_one_message()
        with patch.object(handler, "_write_state_sync", side_effect=OSError("disk full")):
            self.assertFalse(await handler.run_maintenance(force=True))
        before = self.memory.daily_path(date.today()).read_bytes()
        self.assertEqual(before.count(b"recovery experience"), 1)
        self.assertEqual(handler._journal_commits.load()["status"], "prepared")

        retry_llm = _FakeLLMService()
        retry = MemoryHandler(
            memory=self.memory, llm_service=retry_llm, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        self.assertTrue(await retry.run_maintenance(force=True))
        self.assertEqual(retry_llm.diary_calls, [])
        self.assertEqual(self.memory.daily_path(date.today()).read_bytes(), before)
        self.assertEqual(retry._last_processed_message_id, 1)
        self.assertEqual(retry._journal_commits.load()["status"], "completed")

    async def test_prepared_receipt_recovers_failed_daily_replacement_without_model(self):
        handler = self._handler_with_one_message()
        with patch.object(handler._journal_commits, "apply", side_effect=OSError("replace failed")):
            self.assertFalse(await handler.run_maintenance(force=True))
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertEqual(handler._journal_commits.load()["status"], "prepared")
        self.assertTrue(await handler.recover_pending_commit())
        self.assertEqual(len(self.llm.diary_calls), 1)
        self.assertEqual(self.memory.daily_path(date.today()).read_text().count("recovery experience"), 1)
        self.assertEqual(handler._last_processed_message_id, 1)

    async def test_advanced_cursor_without_prepared_diary_requires_review(self):
        handler = self._handler_with_one_message()
        with patch.object(handler._journal_commits, "apply", side_effect=OSError("before write")):
            self.assertFalse(await handler.run_maintenance(force=True))
        receipt = handler._journal_commits.load()
        self.assertTrue(receipt["prepared_content"])
        handler._state_path().write_text(str(receipt["end_inclusive"]))
        for _ in range(2):
            self.assertFalse(await handler.recover_pending_commit())
            self.assertFalse(self.memory.daily_path(date.today()).exists())
            self.assertEqual(handler._journal_commits.load()["status"], "needs_review")
            status = await handler.get_maintenance_status()
            self.assertEqual(status["needs_review"][0]["commit_id"], receipt["commit_id"])
            self.assertEqual(status["backlog"], 1)
        self.assertEqual(len(self.llm.diary_calls), 1)

    async def test_advanced_cursor_with_changed_prefix_requires_review(self):
        handler = self._handler_with_one_message()
        await self.memory.append_daily("old entry")
        with patch.object(handler._journal_commits, "complete", side_effect=OSError("close")):
            self.assertFalse(await handler.run_maintenance(force=True))
        path = self.memory.daily_path(date.today())
        changed = path.read_bytes().replace(b"old entry", b"new entry")
        path.write_bytes(changed)
        self.assertFalse(await handler.recover_pending_commit())
        self.assertEqual(handler._journal_commits.load()["status"], "needs_review")
        self.assertEqual(path.read_bytes(), changed)

    async def test_advanced_cursor_with_truncated_append_keeps_evidence(self):
        handler = self._handler_with_one_message()
        with patch.object(handler._journal_commits, "complete", side_effect=OSError("close")):
            self.assertFalse(await handler.run_maintenance(force=True))
        path = self.memory.daily_path(date.today())
        partial = path.read_bytes()[:-1]
        path.write_bytes(partial)
        self.assertFalse(await handler.recover_pending_commit())
        self.assertEqual(handler._journal_commits.load()["status"], "needs_review")
        self.assertEqual(path.read_bytes(), partial)

    async def test_advanced_cursor_empty_window_needs_no_diary_file(self):
        handler = self._handler_with_one_message()
        self.llm.empty_diary = True
        with patch.object(handler._journal_commits, "complete", side_effect=OSError("close")):
            self.assertFalse(await handler.run_maintenance(force=True))
        self.assertTrue(await handler.recover_pending_commit())
        self.assertFalse(self.memory.daily_path(date.today()).exists())

    async def test_cursor_persisted_receipt_cleanup_preserves_later_user_edit(self):
        handler = self._handler_with_one_message()
        with patch.object(handler._journal_commits, "complete", side_effect=OSError("receipt failure")):
            self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(handler._read_state_sync(), 1)
        await self.memory.append_daily("my later manual note")
        before = self.memory.daily_path(date.today()).read_bytes()
        self.assertTrue(await handler.recover_pending_commit())
        self.assertEqual(self.memory.daily_path(date.today()).read_bytes(), before)
        self.assertEqual(handler._journal_commits.load()["status"], "completed")

    async def test_manual_edit_after_preparation_blocks_recovery_without_overwrite(self):
        handler = self._handler_with_one_message()
        with patch.object(handler._journal_commits, "apply", side_effect=OSError("interrupted")):
            self.assertFalse(await handler.run_maintenance(force=True))
        await self.memory.append_daily("manual edit before recovery")
        before = self.memory.daily_path(date.today()).read_bytes()

        self.assertFalse(await handler.recover_pending_commit())
        self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(self.memory.daily_path(date.today()).read_bytes(), before)
        self.assertEqual(handler._last_processed_message_id, 0)
        self.assertEqual(len(self.llm.diary_calls), 1)
        status = await handler.get_maintenance_status()
        self.assertEqual(status["backlog"], 1)
        self.assertEqual(len(status["needs_review"]), 1)
        self.assertEqual(status["last_maintenance"]["status"], "needs_review")

    async def test_empty_window_recovers_cursor_failure_without_creating_daily(self):
        handler = self._handler_with_one_message()
        self.llm.empty_diary = True
        with patch.object(handler, "_write_state_sync", side_effect=OSError("cursor failure")):
            self.assertFalse(await handler.run_maintenance(force=True))
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertTrue(await handler.recover_pending_commit())
        self.assertEqual(handler._last_processed_message_id, 1)
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertEqual(len(self.llm.diary_calls), 1)

    async def test_corrupt_receipt_blocks_new_window_and_reports_review(self):
        handler = self._handler_with_one_message()
        handler._journal_commits.path.parent.mkdir(parents=True)
        handler._journal_commits.path.write_text("{invalid receipt", encoding="utf-8")
        self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(self.llm.diary_calls, [])
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertEqual(len((await handler.get_maintenance_status())["needs_review"]), 1)

    async def test_projection_failure_does_not_replay_committed_diary(self):
        handler = self._handler_with_one_message()
        with patch.object(handler.projector, "project_messages", AsyncMock(side_effect=RuntimeError("projection failed"))):
            self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(handler._last_processed_message_id, 1)
        before = self.memory.daily_path(date.today()).read_bytes()
        self.assertFalse(await handler.run_maintenance(force=True))
        self.assertEqual(self.memory.daily_path(date.today()).read_bytes(), before)
        self.assertEqual(len(self.llm.diary_calls), 1)

    async def test_cancelling_wait_for_process_lock_does_not_leak_acquisition(self):
        first = self._handler_with_one_message()
        self.llm.diary_gate = asyncio.Event()
        second_llm = _FakeLLMService()
        second = MemoryHandler(
            memory=self.memory, llm_service=second_llm, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        first_task = asyncio.create_task(first.run_maintenance(force=True))
        await asyncio.wait_for(self.llm.diary_started.wait(), 1)
        waiting = asyncio.create_task(second.run_maintenance(force=True))
        await asyncio.sleep(0.05)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, 1)
        self.llm.diary_gate.set()
        self.assertTrue(await first_task)
        self.assertFalse(await asyncio.wait_for(second.run_maintenance(force=True), 1))
        self.assertEqual(second_llm.diary_calls, [])

    async def test_cancellation_drains_disk_commit_before_releasing_process_lock(self):
        first = self._handler_with_one_message()
        started, release = threading.Event(), threading.Event()
        original_apply = first._journal_commits.apply

        def slow_apply(receipt):
            started.set()
            if not release.wait(2):
                raise TimeoutError("test did not release commit")
            return original_apply(receipt)

        second_llm = _FakeLLMService()
        second = MemoryHandler(
            memory=self.memory, llm_service=second_llm, message_storage=self.storage,
            diary_write_batch=_TEST_DIARY_WRITE_BATCH,
        )
        with patch.object(first._journal_commits, "apply", side_effect=slow_apply):
            first_task = asyncio.create_task(first.run_maintenance(force=True))
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            first_task.cancel()
            waiting = asyncio.create_task(second.run_maintenance(force=True))
            await asyncio.sleep(0.05)
            first_task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(first_task.done())
            self.assertFalse(waiting.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first_task
            self.assertFalse(await asyncio.wait_for(waiting, 1))
        self.assertEqual(second_llm.diary_calls, [])
        self.assertEqual(second._last_processed_message_id, 1)
        self.assertEqual(first._journal_commits.load()["status"], "completed")
        self.assertEqual(self.memory.daily_path(date.today()).read_text().count("recovery experience"), 1)

    async def test_cancelled_acquisition_that_already_got_lock_releases_its_handle(self):
        handler = self._handler_with_one_message()
        acquired, release = threading.Event(), threading.Event()
        original_acquire = handler._acquire_process_lock_sync
        handles = []

        def delayed_return(cancelled):
            handle = original_acquire(cancelled)
            handles.append(handle)
            acquired.set()
            if not release.wait(2):
                raise TimeoutError("test did not release acquisition")
            return handle

        with patch.object(handler, "_acquire_process_lock_sync", side_effect=delayed_return):
            pending = asyncio.create_task(handler.run_maintenance(force=True))
            self.assertTrue(await asyncio.to_thread(acquired.wait, 1))
            pending.cancel()
            await asyncio.sleep(0)
            self.assertFalse(pending.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertTrue(handles[0].closed)
        self.assertEqual(self.llm.diary_calls, [])
        self.assertTrue(await asyncio.wait_for(handler.run_maintenance(force=True), 1))

    async def test_cancelled_model_slice_keeps_daily_and_cursor_untouched(self):
        handler = self._handler_with_one_message()
        self.llm.diary_gate = asyncio.Event()
        pending = asyncio.create_task(handler.run_maintenance(force=True))
        await asyncio.wait_for(self.llm.diary_started.wait(), 1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(handler._last_processed_message_id, 0)
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertFalse(handler._journal_commits.path.exists())
        self.llm.diary_gate.set()
        self.assertTrue(await asyncio.wait_for(handler.run_maintenance(force=True), 1))

    async def test_status_reports_completed_window_and_empty_backlog(self):
        handler = self._handler_with_one_message()
        self.assertTrue(await handler.run_maintenance(force=True))
        status = await handler.get_maintenance_status()
        self.assertEqual(status["cursor"], 1)
        self.assertEqual(status["latest_cursor"], 1)
        self.assertEqual(status["backlog"], 0)
        self.assertEqual(status["needs_review"], [])
        self.assertFalse(status["pending_commit"])
        self.assertEqual(status["last_maintenance"]["status"], "completed")

    async def test_generate_previous_weekly_summary_if_missing_writes_summary(self):
        today = date(2026, 5, 18)  # Monday
        week_start = date(2026, 5, 11)
        week_end = date(2026, 5, 17)
        await self.memory.append_daily("Previous week memory", target_date=week_start)

        generated = await self.handler.generate_previous_weekly_summary_if_missing(today=today)

        self.assertTrue(generated)
        summary_text = await self.memory.read_file(self.memory.weekly_path(week_start, week_end))
        self.assertIn("[Summary: weekly 2026-05-11 to 2026-05-17]", summary_text)

    async def test_generate_previous_weekly_summary_if_missing_skips_existing_summary(self):
        today = date(2026, 5, 18)  # Monday
        week_start = date(2026, 5, 11)
        week_end = date(2026, 5, 17)
        await self.memory.append_daily("Previous week memory", target_date=week_start)
        await self.memory.write_summary(self.memory.weekly_path(week_start, week_end), "Existing")

        generated = await self.handler.generate_previous_weekly_summary_if_missing(today=today)

        self.assertFalse(generated)
        self.assertEqual(self.llm.summary_calls, [])
        summary_text = await self.memory.read_file(self.memory.weekly_path(week_start, week_end))
        self.assertEqual(summary_text, "Existing")

    async def test_generate_previous_weekly_summary_if_missing_skips_empty_source(self):
        today = date(2026, 5, 18)  # Monday
        week_start = date(2026, 5, 11)
        week_end = date(2026, 5, 17)

        generated = await self.handler.generate_previous_weekly_summary_if_missing(today=today)

        self.assertFalse(generated)
        self.assertFalse(self.memory.weekly_path(week_start, week_end).exists())

    async def test_generate_previous_monthly_summary_if_missing_writes_summary(self):
        today = date(2026, 5, 1)
        await self.memory.append_daily("April memory", target_date=date(2026, 4, 15))

        generated = await self.handler.generate_previous_monthly_summary_if_missing(today=today)

        self.assertTrue(generated)
        summary_text = await self.memory.read_file(self.memory.monthly_path(2026, 4))
        self.assertIn("[Summary: monthly 2026-04]", summary_text)

    async def test_generate_previous_yearly_summary_if_missing_writes_summary(self):
        today = date(2026, 1, 1)
        await self.memory.write_summary(self.memory.monthly_path(2025, 12), "December recap")

        generated = await self.handler.generate_previous_yearly_summary_if_missing(today=today)

        self.assertTrue(generated)
        summary_text = await self.memory.read_file(self.memory.yearly_path(2025))
        self.assertIn("[Summary: yearly 2025]", summary_text)

    async def test_append_daily_entry_serializes_with_maintenance_to_avoid_cas_conflict(self):
        handler = self._handler_with_one_message()
        self.llm.diary_gate = asyncio.Event()

        maintenance_task = asyncio.create_task(handler.run_maintenance(force=True))
        await asyncio.wait_for(self.llm.diary_started.wait(), 1)

        subconscious_task = asyncio.create_task(
            handler.append_daily_entry("Subconscious internal thought")
        )
        await asyncio.sleep(0.05)
        self.assertFalse(subconscious_task.done())

        self.llm.diary_gate.set()
        self.assertTrue(await asyncio.wait_for(maintenance_task, 1))
        await asyncio.wait_for(subconscious_task, 1)

        status = await handler.get_maintenance_status()
        self.assertEqual(status["needs_review"], [])
        self.assertEqual(status["last_maintenance"]["status"], "completed")
        daily_text = await self.memory.read_file(self.memory.daily_path(date.today()))
        self.assertIn("recovery experience", daily_text)
        self.assertIn("Subconscious internal thought", daily_text)

    async def test_small_tail_flushes_after_message_wait_even_after_restart(self):
        self.storage.append(Message(role=RoleType.USER, sender_id="alice", content="old pending thought",
            timestamp=datetime.now().timestamp() - AgentConfig.DIARY_MAX_WAIT_SECONDS - 1))
        restarted = MemoryHandler(self.memory, self.llm, self.storage, diary_write_batch=20)
        self.assertTrue(await restarted.run_maintenance())
        self.assertEqual(restarted._last_processed_message_id, 1)
        self.assertFalse((self.memory.root / ".last_interaction").exists())

    async def test_zero_max_wait_preserves_batch_threshold(self):
        self.storage.append(Message(role=RoleType.USER, content="old pending", timestamp=1))
        with patch.object(AgentConfig, "DIARY_MAX_WAIT_SECONDS", 0):
            self.assertFalse(await self.handler.run_maintenance())
        self.assertEqual(self.llm.diary_calls, [])

    async def test_worker_coalesces_wakeups_and_keeps_requests_received_during_work(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def maintain():
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return False
        self.handler.run_maintenance = maintain
        worker = self.handler.request_maintenance()
        for _ in range(10):
            self.assertIs(self.handler.request_maintenance(), worker)
        await entered.wait()
        self.assertIs(self.handler.request_maintenance(), worker)
        release.set()
        await worker
        self.assertEqual(len(calls), 2)

    async def test_worker_drains_committed_backlog_in_batches(self):
        for index in range(45):
            self.storage.append(Message(role=RoleType.USER, content=f"thought {index}", timestamp=1))
        await self.handler.request_maintenance()
        self.assertEqual(self.handler._last_processed_message_id, 45)
        self.assertGreater(len(self.llm.diary_calls), 1)

    async def test_periodic_summaries_share_worker_and_isolate_errors(self):
        self.handler.run_maintenance = AsyncMock(return_value=False)
        for today, expected in ((date(2026, 5, 14), (0, 0, 0)),
                                (date(2026, 5, 18), (1, 0, 0)),
                                (date(2026, 7, 1), (0, 1, 0)),
                                (date(2026, 1, 1), (0, 1, 1))):
            with self.subTest(today=today):
                self.handler.generate_previous_weekly_summary_if_missing = AsyncMock()
                self.handler.generate_previous_monthly_summary_if_missing = AsyncMock(side_effect=RuntimeError("summary failed"))
                self.handler.generate_previous_yearly_summary_if_missing = AsyncMock()
                await self.handler.request_maintenance(today=today)
                generators = (self.handler.generate_previous_weekly_summary_if_missing,
                              self.handler.generate_previous_monthly_summary_if_missing,
                              self.handler.generate_previous_yearly_summary_if_missing)
                self.assertEqual(tuple(g.await_count for g in generators), expected)

    async def test_pending_periodic_summary_survives_date_change_before_worker_runs(self):
        self.handler.run_maintenance = AsyncMock(return_value=False)
        self.handler.generate_previous_monthly_summary_if_missing = AsyncMock()
        self.handler.generate_previous_yearly_summary_if_missing = AsyncMock()
        worker = self.handler.request_maintenance(today=date(2026, 1, 1))
        self.assertIs(self.handler.request_maintenance(today=date(2026, 1, 2)), worker)
        await worker
        self.handler.generate_previous_monthly_summary_if_missing.assert_awaited_once_with(today=date(2026, 1, 1))
        self.handler.generate_previous_yearly_summary_if_missing.assert_awaited_once_with(today=date(2026, 1, 1))

    async def test_cancel_worker_allows_clean_restart(self):
        entered = asyncio.Event()
        async def maintain():
            entered.set()
            await asyncio.Event().wait()
        self.handler.run_maintenance = maintain
        worker = self.handler.request_maintenance()
        await entered.wait()
        await self.handler.cancel_maintenance()
        self.assertTrue(worker.cancelled())
        self.handler.run_maintenance = AsyncMock(return_value=False)
        await self.handler.request_maintenance()
        self.handler.run_maintenance.assert_awaited_once()

    async def test_missing_cursor_with_historical_memory_does_not_rebuild_from_messages(self):
        """Copied messages + historical memory without .journal_cursor must not rebuild."""
        historical_day = date.today() - timedelta(days=5)
        await self.memory.append_daily(
            "Pre-existing diary that must stay authoritative",
            target_date=historical_day,
        )
        for index in range(40):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"historical {index}",
                timestamp=1715000000.0 + index,
            ))
        self.assertFalse(self.handler._journal_cursor_file_exists())
        self.assertEqual(self.handler._last_processed_message_id, 0)

        wrote = await self.handler.run_maintenance(force=True)

        self.assertFalse(wrote)
        self.assertEqual(self.llm.diary_calls, [])
        self.assertEqual(self.handler._last_processed_message_id, 40)
        self.assertEqual(self.handler._read_state_sync(), 40)
        self.assertEqual(
            self.handler._last_maintenance.get("status"),
            "bootstrapped",
        )
        diary = await self.memory.read_file(self.memory.daily_path(historical_day))
        self.assertIn("Pre-existing diary that must stay authoritative", diary)
        today_path = self.memory.daily_path(date.today())
        if today_path.exists():
            today_text = await self.memory.read_file(today_path)
            self.assertNotIn("historical 0", today_text)

    async def test_missing_cursor_with_today_diary_only_still_journals_new_messages(self):
        """A live subconscious today-entry must not block the first journal commit."""
        await self.memory.append_daily("Private thought before first journal window")
        for index in range(3):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"live {index}",
                timestamp=1715000000.0 + index,
            ))

        wrote = await self.handler.run_maintenance(force=True)

        self.assertTrue(wrote)
        self.assertEqual(len(self.llm.diary_calls), 1)
        self.assertEqual(self.handler._last_processed_message_id, 3)

    async def test_missing_cursor_without_diary_still_journals_live_backlog(self):
        """Empty memory with a message backlog keeps normal catch-up behavior."""
        for index in range(20):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"live {index}",
                timestamp=1715000000.0 + index,
            ))

        wrote = await self.handler.run_maintenance(force=False)

        self.assertTrue(wrote)
        self.assertEqual(len(self.llm.diary_calls), 1)
        self.assertGreater(self.handler._last_processed_message_id, 0)

    async def test_idle_debounce_defers_active_batch_until_lull_or_hard_cap(self):
        now_ts = datetime.now().timestamp()
        threshold = _TEST_DIARY_WRITE_BATCH - self.handler.window_overlap
        for index in range(threshold):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"active {index}",
                timestamp=now_ts - (threshold - index),
            ))

        # Active conversation: batch threshold met, but newest msg is just seconds old.
        self.assertFalse(await self.handler.run_maintenance(force=False))
        self.assertEqual(self.llm.diary_calls, [])
        self.assertEqual(self.handler._last_maintenance.get("deferred_by"), "idle_debounce")

        # Hard cap (2x threshold) flushes even while conversation is still active.
        for index in range(threshold, threshold * AgentConfig.DIARY_HARD_BATCH_MULTIPLIER):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"active {index}",
                timestamp=now_ts,
            ))
        self.assertTrue(await self.handler.run_maintenance(force=False))
        self.assertEqual(len(self.llm.diary_calls), 1)

    async def test_preface_and_empty_attachment_messages_do_not_trigger_early_slice(self):
        old_ts = datetime.now().timestamp() - AgentConfig.DIARY_IDLE_DEBOUNCE_SECONDS - 60
        for index in range(25):
            self.storage.append(Message(
                role=RoleType.ASSISTANT,
                sender_id="agent",
                content=f"Let me check step {index}.",
                timestamp=old_ts + index,
                metadata={"turn_phase": "preface"},
            ))
        for index in range(5):
            self.storage.append(Message(
                role=RoleType.ASSISTANT,
                sender_id="agent",
                content="",
                timestamp=old_ts + 30 + index,
                metadata={"attachments": [{"name": f"chart_{index}.png"}]},
            ))
        for index in range(3):
            self.storage.append(Message(
                role=RoleType.USER,
                sender_id="alice",
                content=f"real message {index}",
                timestamp=old_ts + 40 + index,
            ))

        # 33 total rows >= batch(20), but only 3 substantive messages < threshold(17).
        self.assertFalse(await self.handler.run_maintenance(force=False))
        self.assertEqual(self.llm.diary_calls, [])

    async def test_cross_midnight_window_splits_into_each_local_date_with_event_timestamp(self):
        day_one = datetime(2026, 12, 14, 23, 55, 0)
        day_two = datetime(2026, 12, 15, 0, 5, 0)
        self.storage.append(Message(
            role=RoleType.USER,
            sender_id="jun",
            content="late night decision",
            timestamp=day_one.timestamp(),
        ))
        self.storage.append(Message(
            role=RoleType.USER,
            sender_id="jun",
            content="after midnight follow-up",
            timestamp=day_two.timestamp(),
        ))

        await self.handler.request_maintenance()
        # request_maintenance drains day_one first, then day_two if eligible; force both via force=True for small tail
        if self.handler._last_processed_message_id < 2:
            self.assertTrue(await self.handler.run_maintenance(force=True))
        if self.handler._last_processed_message_id < 2:
            self.assertTrue(await self.handler.run_maintenance(force=True))

        self.assertEqual(self.handler._last_processed_message_id, 2)
        d1_text = await self.memory.read_file(self.memory.daily_path(date(2026, 12, 14)))
        d2_text = await self.memory.read_file(self.memory.daily_path(date(2026, 12, 15)))
        self.assertIn("## 2026-12-14 23:55", d1_text)
        self.assertIn("late night decision", d1_text)
        self.assertNotIn("after midnight follow-up", d1_text)
        self.assertIn("## 2026-12-15 00:05", d2_text)
        self.assertIn("after midnight follow-up", d2_text)

    async def test_completed_previous_day_tail_flushes_after_idle_without_waiting_max_wait(self):
        yesterday = datetime.now() - timedelta(days=1)
        yesterday_late = yesterday.replace(hour=23, minute=45, second=0, microsecond=0)
        # Ensure message is strictly from a past calendar day and idle > debounce,
        # while still younger than DIARY_MAX_WAIT_SECONDS if run near midnight.
        self.storage.append(Message(
            role=RoleType.USER,
            sender_id="alice",
            content="last thought before midnight",
            timestamp=yesterday_late.timestamp(),
        ))
        with patch.object(AgentConfig, "DIARY_MAX_WAIT_SECONDS", 10**7):
            wrote = await self.handler.run_maintenance(force=False)
        self.assertTrue(wrote)
        self.assertEqual(self.handler._last_processed_message_id, 1)
        text = await self.memory.read_file(self.memory.daily_path(yesterday_late.date()))
        self.assertIn("last thought before midnight", text)

    async def test_consolidate_completed_dailies_merges_archives_and_is_idempotent(self):
        from xagent.components.memory import diary_reader

        today = date(2026, 12, 16)
        yesterday = date(2026, 12, 15)
        raw_page = (
            "\n## 2026-12-15 04:38\n\nFirst slice about light trees.\n"
            "\n## 2026-12-15 23:59\n\nFinal slice about sunrise poster.\n"
        )
        daily_path = self.memory.daily_path(yesterday)
        daily_path.parent.mkdir(parents=True, exist_ok=True)
        daily_path.write_text(raw_page, encoding="utf-8")

        consolidation_calls = []

        async def fake_consolidate(source, journal_date):
            consolidation_calls.append((journal_date, source))
            return "Merged day narrative covering light trees and sunrise poster."

        self.llm.consolidate_daily_diary = fake_consolidate

        count = await self.handler.consolidate_completed_dailies(today=today)
        self.assertEqual(count, 1)
        self.assertEqual(len(consolidation_calls), 1)
        self.assertEqual(consolidation_calls[0][0], "2026-12-15")

        updated = await self.memory.read_file(daily_path)
        self.assertIn("## 2026-12-15\n\nMerged day narrative", updated)
        self.assertNotIn("## 2026-12-15 23:59", updated)
        self.assertEqual(updated.count("## "), 1)
        self.assertEqual(
            self.handler._split_diary_entries(updated),
            ["## 2026-12-15\n\nMerged day narrative covering light trees and sunrise poster."],
        )

        raw_archive = self.handler._daily_raw_path(yesterday)
        self.assertTrue(raw_archive.is_file())
        self.assertEqual(raw_archive.read_text(encoding="utf-8"), raw_page)
        # Hidden raw archive must never leak into diary browsing/search.
        refs = [ref for _, ref, _ in diary_reader.pages(self.memory, "daily", yesterday, yesterday)]
        self.assertEqual(refs, ["diary:2026-12-15"])

        # Second run is a no-op (idempotent) and preserves subsequent manual edits.
        daily_path.write_text(updated + "\nManual note by human.\n", encoding="utf-8")
        self.assertEqual(await self.handler.consolidate_completed_dailies(today=today), 0)
        self.assertEqual(len(consolidation_calls), 1)
        self.assertIn("Manual note by human.", daily_path.read_text(encoding="utf-8"))

    async def test_consolidate_skips_day_with_pending_messages_or_short_single_entry(self):
        today = date(2026, 12, 16)
        day_with_pending = date(2026, 12, 15)
        short_day = date(2026, 12, 14)

        for d, body in (
            (day_with_pending, "\n## 2026-12-15 10:00\n\nSlice 1.\n\n## 2026-12-15 18:00\n\nSlice 2.\n"),
            (short_day, "\n## 2026-12-14 20:00\n\nSingle brief note.\n"),
        ):
            p = self.memory.daily_path(d)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        # Unjournaled message still sitting on 2026-12-15 blocks consolidation of 2026-12-15.
        self.storage.append(Message(
            role=RoleType.USER,
            sender_id="jun",
            content="still pending from yesterday",
            timestamp=datetime(2026, 12, 15, 23, 50, 0).timestamp(),
        ))
        self.llm.consolidate_daily_diary = AsyncMock(return_value="Consolidated")

        self.assertEqual(await self.handler.consolidate_completed_dailies(today=today), 0)
        self.llm.consolidate_daily_diary.assert_not_awaited()

    async def test_monthly_summary_prefers_in_month_weeklies_and_fills_uncovered_days(self):
        # April 2026: Mon 2026-04-06 .. Sun 2026-04-12 is a full in-month ISO week.
        await self.memory.append_daily("Edge day April 2", target_date=date(2026, 4, 2))
        await self.memory.append_daily("Covered daily April 8", target_date=date(2026, 4, 8))
        await self.memory.write_summary(
            self.memory.weekly_path(date(2026, 4, 6), date(2026, 4, 12)),
            "Weekly recap for April 6-12",
        )

        generated = await self.handler.generate_previous_monthly_summary_if_missing(today=date(2026, 5, 1))
        self.assertTrue(generated)
        self.assertEqual(len(self.llm.summary_calls), 1)
        source, period, label = self.llm.summary_calls[0]
        self.assertEqual((period, label), ("monthly", "2026-04"))
        self.assertIn("Edge day April 2", source)
        self.assertIn("Weekly recap for April 6-12", source)
        self.assertNotIn("Covered daily April 8", source)

    async def test_oversized_summary_source_chunks_and_reduces_within_budget(self):
        today = date(2026, 5, 18)
        for day_offset in range(7):
            day = date(2026, 5, 11) + timedelta(days=day_offset)
            await self.memory.append_daily(f"Day {day_offset} " + ("内容" * 800), target_date=day)

        with patch.object(AgentConfig, "DIARY_SUMMARY_SOURCE_MAX_CHARS", 4000):
            generated = await self.handler.generate_previous_weekly_summary_if_missing(today=today)

        self.assertTrue(generated)
        # Multiple partial chunk summaries + 1 final reduction call.
        self.assertGreaterEqual(len(self.llm.summary_calls), 3)
        self.assertEqual(self.llm.summary_calls[-1][2], "2026-05-11 to 2026-05-17")

    async def test_earlier_diary_entry_recalls_chinese_topic_without_quotes(self):
        target_day = date(2026, 12, 16)
        yesterday = date(2026, 12, 15)
        await self.memory.append_daily(
            "昨晚和 Jun 讨论了灯阵布局和日出海报的声波样式，还没量灯杆高度。",
            target_date=yesterday,
        )
        recalled = await self.handler._earlier_diary_entry(
            [{"content": "今天我们继续聊一下灯阵布局和灯杆高度的问题"}],
            target_day,
        )
        self.assertIn("灯阵布局", recalled)
        self.assertIn("灯杆高度", recalled)


if __name__ == "__main__":
    unittest.main()
