"""Unit tests for the single-exit subconscious loop and self-visible ledger."""

import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from xagent.components.memory import Note, RelationshipCard
from xagent.core.agent import Agent
from xagent.core.config import AgentConfig
from xagent.core.handlers.message import MessageHandler
from xagent.core.handlers.model import ModelStreamEvent
from xagent.core.inbox import INBOX_KIND_METADATA_KEY
from xagent.core.runtime.subconscious import (
    ContactEntry,
    SubconsciousDelivery,
    SubconsciousLoop,
    load_contacts,
    load_ledger,
    persist_subconscious_delivery,
    resolve_contacts_path,
    resolve_ledger_path,
    save_contacts,
    upsert_contact,
)
from xagent.schemas import Message, MessageType, RoleType


def _quiet_decision() -> dict:
    return {"action": "quiet", "recipient": None, "text": None, "source_id": None, "hold_id": None}


def _speak_decision(recipient: str, text: str, source_id: int | None = None, *, hold_id: int | None = None) -> dict:
    return {"action": "speak", "recipient": recipient, "text": text, "source_id": source_id, "hold_id": hold_id}


def _hold_decision(text: str, recipient: str | None = None, source_id: int | None = None) -> dict:
    return {"action": "hold", "recipient": recipient, "text": text, "source_id": source_id, "hold_id": None}


class ContactManagementTests(unittest.TestCase):
    """Tests for the persistent contacts registry."""

    def test_load_contacts_empty_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            contacts_file = Path(tmpdir) / "contacts.json"
            contacts = load_contacts(contacts_file)
            self.assertEqual(contacts, [])

    def test_save_and_load_contacts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            contacts_file = Path(tmpdir) / "contacts.json"
            contacts = [
                ContactEntry(
                    channel="weixin",
                    user_id="wx_123",
                    target={"user_id": "wx_123", "sender_name": "张三"},
                    last_seen="2026-06-22 15:30:00",
                    interaction_count=5,
                ),
            ]
            save_contacts(contacts_file, contacts)
            loaded = load_contacts(contacts_file)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].channel, "weixin")
            self.assertEqual(loaded[0].user_id, "wx_123")
            self.assertEqual(loaded[0].target["user_id"], "wx_123")
            self.assertEqual(loaded[0].interaction_count, 5)

    def test_upsert_contact_new(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            contacts_file = Path(tmpdir) / "contacts.json"
            upsert_contact(
                contacts_file,
                channel="weixin",
                user_id="wx_456",
                target={"user_id": "wx_456"},
            )
            loaded = load_contacts(contacts_file)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].channel, "weixin")
            self.assertEqual(loaded[0].interaction_count, 1)

    def test_upsert_contact_existing_updates_count(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            contacts_file = Path(tmpdir) / "contacts.json"
            upsert_contact(
                contacts_file,
                channel="api",
                user_id="user_1",
                target={"user_id": "user_1"},
            )
            upsert_contact(
                contacts_file,
                channel="api",
                user_id="user_1",
                target={"user_id": "user_1", "extra": "value"},
            )
            loaded = load_contacts(contacts_file)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].interaction_count, 2)
            self.assertEqual(loaded[0].target["extra"], "value")

    def test_upsert_contact_different_channels_independent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            contacts_file = Path(tmpdir) / "contacts.json"
            upsert_contact(contacts_file, "api", "user_1", {"user_id": "user_1"})
            upsert_contact(contacts_file, "weixin", "user_1", {"user_id": "user_1"})
            loaded = load_contacts(contacts_file)
            self.assertEqual(len(loaded), 2)

    def test_resolve_contacts_and_ledger_paths(self):
        workspace = Path("/tmp/test_workspace")
        self.assertEqual(resolve_contacts_path(workspace), workspace / "contacts.json")
        self.assertEqual(resolve_ledger_path(workspace), workspace / ".subconscious_ledger.json")


class SubconsciousSingleExitTests(unittest.TestCase):
    def test_agent_has_no_subconscious_note_side_channel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent = Agent(client=object(), workspace=tmpdir)
            self.assertFalse(hasattr(agent, "record_subconscious_thought"))

    def test_delivery_dataclass_has_no_internal_content_field(self):
        contact = ContactEntry("api", "alice", {"user_id": "alice"}, "")
        delivery = SubconsciousDelivery("hello", contact, datetime.now())
        self.assertFalse(hasattr(delivery, "internal_content"))


class SubconsciousLoopTests(unittest.TestCase):
    class _ModelClientStub:
        def __init__(self, event_batches):
            self.event_batches = list(event_batches)
            self.calls = []

        async def model_turn_events(self, **kwargs):
            self.calls.append(kwargs)
            events = self.event_batches.pop(0) if self.event_batches else []
            for event in events:
                yield event

    @staticmethod
    def _json_event(payload: dict) -> ModelStreamEvent:
        return ModelStreamEvent(type="text", delta=json.dumps(payload))

    def _set_model_events(self, agent: MagicMock, event_batches) -> None:
        agent.model_client = self._ModelClientStub(event_batches)

    def _set_model_json(self, agent: MagicMock, payload: dict) -> None:
        self._set_model_events(agent, [[self._json_event(payload)]])

    def _make_agent_mock(self) -> MagicMock:
        agent = MagicMock()
        agent.system_prompt = "You are a helpful assistant."
        agent.supports_vision = True
        agent.recent_messages = AgentConfig.DEFAULT_RECENT_MESSAGES
        agent.max_agent_loops = AgentConfig.DEFAULT_MAX_AGENT_LOOPS
        agent.max_concurrent_tools = AgentConfig.DEFAULT_MAX_CONCURRENT_TOOLS
        agent._assistant_sender_id = "agent"
        memory_handler = MagicMock()
        memory_handler.get_subconscious_context.return_value = "Recent memory content."
        memory_handler.get_notebook_context.return_value = ""
        memory_handler.get_relationship_context = AsyncMock(return_value="")
        agent.memory_handler = memory_handler
        message_handler = MessageHandler(MagicMock(), system_prompt=agent.system_prompt)
        message_handler.get_recent_messages = AsyncMock(return_value=[])
        message_handler.store_context_event = AsyncMock()
        agent.message_handler = message_handler
        self._set_model_json(agent, _quiet_decision())
        tool_manager = MagicMock()
        tool_manager._tools = {
            "web_search": MagicMock(),
            "send_file": MagicMock(),
        }
        tool_manager.cached_tool_specs = [{"type": "function", "function": {"name": "web_search"}}]
        agent.tool_manager = tool_manager
        agent.tool_executor = MagicMock()
        agent.tool_executor.handle_tool_calls = AsyncMock(return_value=None)
        agent._workspace_context = MagicMock(return_value=AgentConfig.build_workspace_context("/tmp/workspace"))
        agent._skills_catalog_context = MagicMock(return_value="Available skill: test")
        return agent

    def test_quiet_context_keeps_experience_without_empty_outreach_sections(self):
        agent = self._make_agent_mock()
        agent.message_handler.get_recent_messages = AsyncMock(return_value=[
            Message(role=RoleType.USER, sender_id="alice", content="你好，今天心情怎么样？", timestamp=1716000000.0),
            Message(role=RoleType.ASSISTANT, sender_id=None, content="挺好的！", timestamp=1716000001.0),
        ])
        self._set_model_json(agent, _quiet_decision())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            recent_experience = next(msg for msg in messages if msg.get("name") == AgentConfig.RECENT_EXPERIENCE_NAME)
            self.assertIn("<recent_experience>", recent_experience["content"])
            self.assertIn("[speaker=alice]", recent_experience["content"])
            self.assertIn("今天心情怎么样", recent_experience["content"])
            self.assertIn("[speaker=ME]", recent_experience["content"])
            self.assertIn("挺好的", recent_experience["content"])

            names = [msg.get("name") for msg in messages]
            self.assertNotIn("subconscious_ledger", names)
            self.assertNotIn("subconscious_recipients", names)
            self.assertEqual(names[-1], AgentConfig.CURRENT_TASK_NAME)

            current_task = next(msg for msg in messages if msg.get("name") == AgentConfig.CURRENT_TASK_NAME)
            self.assertIn('mode="subconscious_json"', current_task["content"])
            self.assertIn("Return JSON only", current_task["content"])
            self.assertIn("use `quiet` with all other fields null", current_task["content"])
            self.assertIn('"action": "speak" | "hold" | "quiet"', current_task["content"])
            self.assertNotIn("Private `note`", current_task["content"])
            self.assertIn("Honor contact preferences", current_task["content"])
            current_time = current_task["content"].split("Current time: ", 1)[1].splitlines()[0]
            self.assertIsNotNone(datetime.fromisoformat(current_time).utcoffset())
            self.assertIn("listed identifier and language", current_task["content"])

    def test_recent_messages_empty_uses_named_recent_experience_layer(self):
        agent = self._make_agent_mock()
        agent.message_handler.get_recent_messages = AsyncMock(return_value=[])

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            recent_experience = next(msg for msg in messages if msg.get("name") == AgentConfig.RECENT_EXPERIENCE_NAME)
            self.assertIn("[No recent experience]", recent_experience["content"])
            recent_memory = next(msg for msg in messages if msg.get("name") == AgentConfig.RECENT_MEMORY_NAME)
            self.assertIn("Recent memory content", recent_memory["content"])

    def test_subconscious_uses_wider_memory_context_when_available(self):
        agent = self._make_agent_mock()
        agent.memory_handler.get_subconscious_context = AsyncMock(
            return_value="Recent daily diary plus longer-range summaries."
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            recent_memory = next(msg for msg in messages if msg.get("name") == AgentConfig.RECENT_MEMORY_NAME)
            self.assertIn("longer-range summaries", recent_memory["content"])
            agent.memory_handler.get_subconscious_context.assert_awaited_once()

    def test_subconscious_injects_the_notebook_recalled_against_recent_diary(self):
        agent = self._make_agent_mock()
        agent.memory_handler.get_subconscious_context = AsyncMock(
            return_value="I spent the morning dialling in the grinder."
        )
        agent.memory_handler.get_notebook_context = AsyncMock(
            return_value="[pinned]\n- (notes:202608190930) Grinder reads two clicks coarse"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            notebook = next(
                msg
                for msg in messages
                if msg.get("name") == AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME
            )
            self.assertIn("two clicks coarse", notebook["content"])
            self.assertNotIn(
                AgentConfig.NOTEBOOK_CONTEXT_NAME,
                {msg.get("name") for msg in messages},
            )
            kwargs = agent.memory_handler.get_notebook_context.await_args.kwargs
            self.assertIn("dialling in the grinder", kwargs["current_text"])

    def test_subconscious_ignores_a_non_text_notebook_context(self):
        agent = self._make_agent_mock()
        agent.memory_handler.get_notebook_context = MagicMock(return_value=object())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            names = {msg.get("name") for msg in agent.model_client.calls[0]["messages"]}
            self.assertNotIn(AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME, names)

    def test_subconscious_omits_tools_and_skills(self):
        agent = self._make_agent_mock()
        agent.system_prompt = "I am a test identity."
        agent.message_handler.system_prompt = agent.system_prompt

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            instructions = agent.model_client.calls[0]["instructions"]

            names = {i.get("name") for i in instructions}
            self.assertIn(AgentConfig.CORE_INTERACTION_RULES_NAME, names)
            self.assertIn(AgentConfig.IDENTITY_CONTEXT_NAME, names)
            self.assertNotIn(AgentConfig.CURRENT_MODE_NAME, names)
            self.assertNotIn(AgentConfig.TOOL_POLICY_NAME, names)
            self.assertNotIn(AgentConfig.WORKSPACE_CONTEXT_NAME, names)
            self.assertNotIn(AgentConfig.SKILLS_CATALOG_NAME, names)
            self.assertNotIn(AgentConfig.CAPABILITY_LIMITS_NAME, names)

            self.assertEqual(agent.model_client.calls[0]["tool_specs"], [])
            agent._workspace_context.assert_not_called()
            agent._skills_catalog_context.assert_not_called()

    def test_working_context_injected_into_subconscious_prompt(self):
        from xagent.core.working_context import WorkingContextView

        agent = self._make_agent_mock()
        agent._working_context_for_turn = AsyncMock(
            return_value=WorkingContextView(
                summary="Earlier we discussed Redis cluster failover.",
                covers_through_cursor=18,
            )
        )
        self._set_model_json(agent, _quiet_decision())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            recent_experience = next(
                msg for msg in messages if msg.get("name") == AgentConfig.RECENT_EXPERIENCE_NAME
            )
            self.assertIn("[Earlier working context]", recent_experience["content"])
            self.assertIn("Earlier we discussed Redis cluster failover.", recent_experience["content"])

    def test_notebook_recall_query_excludes_long_term_summaries(self):
        agent = self._make_agent_mock()
        agent.memory_handler.get_subconscious_context = AsyncMock(
            return_value=(
                "Longer-range diary summaries:\n"
                "[yearly: 2025]\nYearly macro keywords alpha beta\n\n"
                "[monthly: 2026-04]\nMonthly recap gamma delta\n\n"
                "[weekly: 2026-05-01_2026-05-07]\nWeekly digest epsilon\n\n"
                "Recent daily diary:\n"
                "## 2026-05-18\nToday we debugged the Raft consensus election timeout."
            )
        )
        agent.message_handler.get_recent_messages = AsyncMock(return_value=[
            Message(role=RoleType.USER, sender_id="alice", content="Check the leader lease.", timestamp=1716000000.0),
        ])
        agent.memory_handler.get_notebook_context = AsyncMock(return_value="")
        self._set_model_json(agent, _quiet_decision())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            agent.memory_handler.get_notebook_context.assert_awaited_once()
            query = agent.memory_handler.get_notebook_context.call_args.kwargs["current_text"]
            self.assertIn("Raft consensus election timeout", query)
            self.assertIn("Check the leader lease", query)
            self.assertNotIn("Yearly macro keywords", query)
            self.assertNotIn("Monthly recap", query)
            self.assertNotIn("Weekly digest", query)

    def test_subconscious_message_shows_recipient_in_recent_experience(self):
        agent = self._make_agent_mock()
        agent.message_handler.get_recent_messages = AsyncMock(return_value=[
            Message(
                role=RoleType.ASSISTANT,
                sender_id="agent",
                recipient_id="wx_123",
                channel="weixin",
                content="Just remembered that book you asked about.",
                timestamp=1716000000.0,
                metadata={
                    "subconscious": {
                        "source": "subconscious",
                        "recipient": {
                            "channel": "weixin",
                            "user_id": "wx_123",
                            "target": {"user_id": "wx_123", "sender_name": "张三"},
                        },
                    }
                },
            ),
        ])
        self._set_model_json(agent, _quiet_decision())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            messages = agent.model_client.calls[0]["messages"]
            recent_experience = next(
                msg for msg in messages if msg.get("name") == AgentConfig.RECENT_EXPERIENCE_NAME
            )
            self.assertIn("[to=张三(wx_123)]", recent_experience["content"])

    def test_legacy_reflection_events_do_not_crowd_out_sources_window(self):
        agent = self._make_agent_mock()
        agent.recent_messages = 2
        history = [
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Important request from Alice",
                timestamp=1716000000.0,
                metadata={AgentConfig.MESSAGE_STORAGE_CURSOR_KEY: 1},
            ),
            Message(
                role=RoleType.ASSISTANT,
                type=MessageType.CONTEXT_EVENT,
                content="Legacy inward thought 1",
                timestamp=1716000010.0,
                metadata={"source": "subconscious", "event_type": "subconscious_thought", AgentConfig.MESSAGE_STORAGE_CURSOR_KEY: 2},
            ),
            Message(
                role=RoleType.ASSISTANT,
                type=MessageType.CONTEXT_EVENT,
                content="Legacy inward thought 2",
                timestamp=1716000020.0,
                metadata={"source": "subconscious", "event_type": "subconscious_thought", AgentConfig.MESSAGE_STORAGE_CURSOR_KEY: 3},
            ),
        ]
        agent.message_handler.get_recent_messages = AsyncMock(return_value=history)
        self._set_model_json(agent, _quiet_decision())

        with tempfile.TemporaryDirectory() as tmpdir:
            loop = SubconsciousLoop(agent, workspace=Path(tmpdir))
            loop._next_think_at = 0
            asyncio.run(loop.maybe_think())

            sources_msg = next(m["content"] for m in agent.model_client.calls[0]["messages"]
                               if m.get("name") == "subconscious_sources")
            sources = json.loads(sources_msg.split("\n", 2)[2])
            self.assertEqual([item["id"] for item in sources], [1])
            self.assertIn(1, loop._source_ids)


class FixedIntervalAndLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from types import SimpleNamespace
        from xagent.core.inbox import AgentInbox

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = SimpleNamespace(inbox=AgentInbox())
        self.sink = AsyncMock()
        self.loop = SubconsciousLoop(
            self.agent,
            workspace=Path(self.tmp.name),
            interval_seconds=60,
            delivery_sink=self.sink,
            deliverable_channels={"api", "weixin"},
        )
        self.loop.record_interaction("api", "Alice", {"sender_name": "Same"})
        self.loop.record_interaction("weixin", "Alice", {"sender_name": "Same"})
        self.loop._generate_subconscious_thought = AsyncMock(
            return_value=_speak_decision("api:Alice", "New insight")
        )
        self.loop._delivery_retry_delay_seconds = 0

    async def due(self):
        self.loop._next_think_at = 0
        await self.loop.maybe_think()

    async def test_fixed_schedule_and_no_immediate_start(self):
        await self.loop.maybe_think()
        self.loop._generate_subconscious_thought.assert_not_called()
        await self.due()
        await self.loop.maybe_think()
        self.assertEqual(self.sink.await_count, 1)

    def restart_at(self, now, interval=60):
        loop = SubconsciousLoop(
            self.agent, workspace=Path(self.tmp.name), interval_seconds=interval, now_provider=lambda: now,
        )
        loop._generate_subconscious_thought = AsyncMock(return_value=_quiet_decision())
        return loop

    async def test_restart_preserves_remaining_interval_across_repeated_restarts(self):
        start = datetime(2026, 12, 23, 10, 0, 37, tzinfo=timezone.utc)
        self.loop = self.restart_at(start)
        await self.due()
        with patch("xagent.core.runtime.subconscious.time") as clock:
            clock.monotonic.return_value = 100
            first = self.restart_at(start + timedelta(seconds=20))
            await first.maybe_think()
            first._generate_subconscious_thought.assert_not_awaited()
            clock.monotonic.return_value = 500
            second = self.restart_at(start + timedelta(seconds=45))
            clock.monotonic.return_value = 514
            await second.maybe_think()
            second._generate_subconscious_thought.assert_not_awaited()
            clock.monotonic.return_value = 515
            await second.maybe_think()
            second._generate_subconscious_thought.assert_awaited_once()

    async def test_restart_overdue_legacy_ledger_waits_for_idle_then_runs_once(self):
        now = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
        legacy = {"last_reflection_at": (now - timedelta(hours=2)).isoformat()}
        self.loop.ledger_file.write_text(json.dumps(legacy))
        disabled = self.restart_at(now, interval=0)
        await disabled.maybe_think()
        disabled._generate_subconscious_thought.assert_not_awaited()
        loop = self.restart_at(now)
        await self.agent.inbox.acquire_turn()
        try:
            await loop.maybe_think()
            loop._generate_subconscious_thought.assert_not_awaited()
            self.assertEqual(json.loads(loop.ledger_file.read_text()), legacy)
        finally:
            self.agent.inbox.release_turn()
        await loop.maybe_think()
        await loop.maybe_think()
        loop._generate_subconscious_thought.assert_awaited_once()

    async def test_restart_counts_failed_and_interrupted_attempts(self):
        now = datetime(2026, 12, 23, 10, 0, 37, tzinfo=timezone.utc)
        previous = (now - timedelta(hours=2)).isoformat()
        for error in (RuntimeError("provider down"), InterruptedError()):
            with self.subTest(error=type(error).__name__):
                self.loop.ledger_file.write_text(json.dumps({"last_reflection_at": previous}))
                self.loop = self.restart_at(now)
                self.loop._generate_subconscious_thought.side_effect = error
                await self.due()
                ledger = load_ledger(self.loop.ledger_file)
                self.assertEqual(ledger["last_attempt_at"], now.isoformat())
                self.assertEqual(ledger["last_reflection_at"], previous)
                self.assertEqual(ledger["cycles"], [])
                with patch("xagent.core.runtime.subconscious.time") as clock:
                    clock.monotonic.return_value = 100
                    restarted = self.restart_at(now + timedelta(seconds=10))
                    self.assertEqual(restarted._next_think_at, 150)

    async def test_attempt_is_persisted_before_model_work_even_on_shutdown(self):
        now = datetime(2026, 12, 23, 10, 0, 37, tzinfo=timezone.utc)
        self.loop = self.restart_at(now)

        async def cancel_during_generation(contacts):
            ledger = load_ledger(self.loop.ledger_file)
            self.assertEqual(ledger["last_attempt_at"], now.isoformat())
            self.assertFalse(ledger["has_reflected"])
            raise asyncio.CancelledError

        self.loop._generate_subconscious_thought.side_effect = cancel_during_generation
        with self.assertRaises(asyncio.CancelledError):
            await self.due()
        restarted = self.restart_at(now + timedelta(seconds=30), interval=30)
        await restarted.maybe_think()
        restarted._generate_subconscious_thought.assert_awaited_once()

    def test_restart_missing_invalid_or_future_time_waits_full_interval(self):
        now = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
        with patch("xagent.core.runtime.subconscious.time") as clock:
            clock.monotonic.return_value = 100
            for timestamp in (None, "bad timestamp", (now + timedelta(hours=1)).isoformat()):
                with self.subTest(timestamp=timestamp):
                    self.loop.ledger_file.write_text(json.dumps({"last_attempt_at": timestamp}))
                    self.assertEqual(self.restart_at(now)._next_think_at, 160)

    async def test_busy_keeps_due_opportunity(self):
        await self.agent.inbox.acquire_turn()
        await self.due()
        self.assertEqual(self.loop._next_think_at, 0)
        self.agent.inbox.release_turn()
        await self.loop.maybe_think()
        self.sink.assert_awaited_once()

    async def test_repeated_silence_and_errors_do_not_change_interval(self):
        for result in (_quiet_decision(), RuntimeError("provider down")):
            self.loop._generate_subconscious_thought.side_effect = result if isinstance(result, Exception) else None
            self.loop._generate_subconscious_thought.return_value = result
            for _ in range(6):
                before = time.monotonic()
                await self.due()
                self.assertAlmostEqual(self.loop._next_think_at - before, 60, delta=1)

    async def test_exact_recipient_without_relationship_card(self):
        await self.due()
        self.assertEqual(self.sink.call_args.args[0].recipient.channel, "api")
        self.assertEqual(self.sink.call_args.args[0].recipient.user_id, "Alice")

    async def test_invalid_recipients_never_fallback(self):
        for recipient in ("Alice", "Same", "api:alice", "api:unknown"):
            self.loop._generate_subconscious_thought.return_value = _speak_decision(recipient, "Private")
            await self.due()
        self.sink.assert_not_called()

    async def test_short_completed_request_invalidates_whole_result(self):
        async def generate(contacts):
            await self.agent.inbox.acquire_turn()
            self.agent.inbox.release_turn()
            return _speak_decision("api:Alice", "Old")

        self.loop._generate_subconscious_thought.side_effect = generate
        await self.due()
        self.sink.assert_not_called()
        self.assertEqual(load_ledger(self.loop.ledger_file)["cycles"], [])

    async def test_delivery_failure_recorded_in_ledger_and_does_not_block_next_cycle(self):
        self.sink.side_effect = RuntimeError("disconnected")
        await self.due()
        self.assertEqual(self.sink.await_count, 3)
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["spoken"][-1]["delivery"], "failed")
        self.assertEqual(ledger["spoken"][-1]["echo"], "not_delivered")
        self.assertEqual(ledger["consecutive_silent_cycles"], 1)

        self.sink.side_effect = None
        await self.due()
        self.assertEqual(self.sink.await_count, 4)
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["spoken"][-1]["delivery"], "sent")
        self.assertEqual(ledger["consecutive_silent_cycles"], 0)

    async def test_permanent_error_does_not_retry(self):
        self.sink.side_effect = ValueError("bad target")
        await self.due()
        self.sink.assert_awaited_once()

    async def test_uncertain_delivery_is_not_retried(self):
        from xagent.core.runtime.task_receipts import DeliveryUncertainError

        self.sink.side_effect = DeliveryUncertainError("may have partially played")
        await self.due()
        self.sink.assert_awaited_once()
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["spoken"][-1]["delivery"], "uncertain")
        self.assertEqual(ledger["spoken"][-1]["echo"], "delivery_uncertain")

    async def test_interruption_during_retry_stops_resending(self):
        async def sink(delivery):
            ticket = self.agent.inbox.reserve_turn()
            self.agent.inbox.discard(ticket)
            raise RuntimeError("disconnected")

        self.sink.side_effect = sink
        await self.due()
        self.sink.assert_awaited_once()

    async def test_restart_ignores_legacy_state(self):
        state = Path(self.tmp.name) / ".runtime" / "subconscious_state.json"
        state.parent.mkdir()
        state.write_text('{"stale_streak": 100, "unanswered_outbound": {"api:Alice": 99}}')
        loop = SubconsciousLoop(self.agent, workspace=Path(self.tmp.name), interval_seconds=60)
        self.assertGreater(loop._next_think_at, time.monotonic())
        self.assertFalse(hasattr(loop, "_stale_streak"))
        self.assertTrue(state.exists())

    async def test_disabled_and_concurrent_cycles(self):
        self.loop._interval = 0
        await self.due()
        self.loop._generate_subconscious_thought.assert_not_called()
        self.loop._interval = 60

        async def generate(contacts):
            await asyncio.sleep(0)
            return _quiet_decision()

        self.loop._generate_subconscious_thought.side_effect = generate
        self.loop._next_think_at = 0
        await asyncio.gather(self.loop.maybe_think(), self.loop.maybe_think())
        self.loop._generate_subconscious_thought.assert_awaited_once()

    def test_json_protocol_enforces_single_exit_invariants(self):
        invalid_payloads = (
            "raw thought",
            '{"action":',
            "[]",
            '{"note": null, "message": null}',
            '{"internal_content": "old", "worthy": true}',
            '{"action": "unknown", "recipient": null, "text": null, "source_id": null}',
            '{"action": "speak", "recipient": "api:Alice", "text": "", "source_id": null}',
            '{"action": "speak", "recipient": null, "text": "Hello", "source_id": null}',
            '{"action": "hold", "recipient": "api:Alice", "text": "   ", "source_id": null}',
            '{"action": "quiet", "recipient": "api:Alice", "text": null, "source_id": null}',
            '{"action": "quiet", "recipient": null, "text": "Not actually quiet", "source_id": null}',
            '{"action": "quiet", "recipient": null, "text": null, "source_id": 3}',
            '{"action": "speak", "recipient": "api:Alice", "text": "Hi", "source_id": 0}',
            '{"action": "quiet", "extra": 1}',
            '{"action": "quiet", "hold_id": 1}',
            '{"action": "speak", "recipient": "api:Alice", "text": "Hi", "hold_id": true}',
        )
        for text in invalid_payloads:
            with self.subTest(text=text), self.assertRaises(ValueError):
                SubconsciousLoop._parse_subconscious_json(text)

        fenced = '```json\n{"action": "quiet", "recipient": null, "text": null, "source_id": null}\n```'
        self.assertEqual(SubconsciousLoop._parse_subconscious_json(fenced), _quiet_decision())
        self.assertEqual(
            SubconsciousLoop._parse_subconscious_json(
                '{"action": "hold", "recipient": "api:Alice", "text": "Late night, ask tomorrow.", "source_id": "5"}'
            ),
            _hold_decision("Late night, ask tomorrow.", recipient="api:Alice"),
        )
        self.assertEqual(
            SubconsciousLoop._parse_subconscious_json(
                '{"action": "speak", "recipient": "api:Alice", "text": "Result ready.", "source_id": "5"}'
            ),
            _speak_decision("api:Alice", "Result ready.", source_id=5),
        )

    async def test_hold_with_model_supplied_source_id_leaves_result_available_for_delivery(self):
        workspace = Path(self.tmp.name)
        agent = Agent(client=object(), workspace=workspace)
        stored = await agent.message_storage.add_messages(
            Message(role=RoleType.ENVIRONMENT, content="Scan complete.", channel="api", recipient_id="Alice")
        )
        source_id = stored[0].metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY]
        reason = "Wait until Alice's meeting ends to send the scan result."
        speak = _speak_decision("api:Alice", "Your scan is complete.", source_id)
        decisions = iter([_hold_decision(reason, "api:Alice", source_id), speak, speak.copy()])

        class Client:
            async def model_turn_events(self, **kwargs):
                yield ModelStreamEvent(type="text", delta=json.dumps(next(decisions)))

        agent.model_client = Client()
        self.loop = SubconsciousLoop(
            agent, workspace=workspace, interval_seconds=60,
            delivery_sink=self.sink, deliverable_channels={"api"},
        )
        await self.due()
        self.sink.assert_not_awaited()
        held, = json.loads(self.loop.ledger_file.read_text(encoding="utf-8"))["held"]
        self.assertEqual((held["recipient"], held["reason"], held["status"]), ("api:Alice", reason, "open"))
        self.assertIsNone(held["source_id"])
        speak["hold_id"] = held["hold_id"]
        with sqlite3.connect(agent.message_storage.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM proactive_receipts").fetchone()[0], 0)

        await self.due()
        await self.due()
        self.sink.assert_awaited_once()
        self.assertEqual(self.sink.await_args.args[0].content, speak["text"])
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["held"][0]["status"], "followed_up")
        self.assertEqual([item["source_id"] for item in ledger["spoken"]], [source_id])

    async def test_two_holds_for_one_recipient_close_independently_across_restart(self):
        workspace = Path(self.tmp.name)
        agent = Agent(client=object(), workspace=workspace)
        decisions = [
            _hold_decision("Ask about Friday's trip.", "api:Alice"),
            _hold_decision("Send the scan after the meeting.", "api:Alice"),
            _speak_decision("api:Alice", "Here's the book you asked about."),
        ]
        prompts = []

        class Client:
            async def model_turn_events(self, **kwargs):
                prompts.append(kwargs)
                yield ModelStreamEvent(type="text", delta=json.dumps(decisions.pop(0)))

        agent.model_client = Client()

        async def sink(delivery):
            await persist_subconscious_delivery(agent, delivery, channel="api", recipient_id=delivery.recipient.user_id)
            await self.sink(delivery)

        def restart():
            self.loop = SubconsciousLoop(agent, workspace=workspace, interval_seconds=60,
                                         delivery_sink=sink, deliverable_channels={"api"})

        restart()
        self.loop.record_interaction("api", "Bob", {"user_id": "Bob"})
        for _ in range(3):
            await self.due()
        held = load_ledger(self.loop.ledger_file)["held"]
        self.assertEqual([item["status"] for item in held], ["open", "open"])
        trip, scan = [item["hold_id"] for item in held]
        self.assertNotEqual(trip, scan)
        await agent.message_storage.add_messages(Message(role=RoleType.USER, sender_id="Alice",
                                                        channel="api", content="Thanks for the book."))
        decisions.extend([
            _speak_decision("api:Bob", "Wrong recipient.", hold_id=scan),
            _speak_decision("api:Alice", "Your scan is ready.", hold_id=scan),
            _quiet_decision(),
            _speak_decision("api:Alice", "How was the trip?", hold_id=trip),
        ])
        await self.due()
        self.sink.assert_awaited_once()
        before_delivery = self.loop.ledger_file.read_bytes()
        await self.due()
        self.assertEqual(self.sink.await_count, 2)
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual([item["status"] for item in ledger["held"]], ["open", "followed_up"])
        self.assertEqual(ledger["spoken"][-1]["hold_id"], scan)

        # Crash after the channel persisted the delivery but before the ledger commit.
        self.loop.ledger_file.write_bytes(before_delivery)
        restart()
        await self.due()
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual([item["status"] for item in ledger["held"]], ["open", "followed_up"])
        prompt = next(m["content"] for m in prompts[-1]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn(f"hold_id={trip}", prompt)
        allowed = prompts[-1]["response_format"]["json_schema"]["schema"]["properties"]["hold_id"]["enum"]
        self.assertEqual(allowed, [None, trip])
        await self.due()
        self.assertEqual(self.sink.await_count, 3)
        self.assertEqual([item["status"] for item in load_ledger(self.loop.ledger_file)["held"]],
                         ["followed_up", "followed_up"])

    async def test_failed_followup_leaves_the_hold_open(self):
        generate = self.loop._generate_subconscious_thought
        generate.return_value = _hold_decision("Send the scan after the meeting.", "api:Alice")
        await self.due()
        held, = load_ledger(self.loop.ledger_file)["held"]
        generate.return_value = _speak_decision("api:Alice", "The scan is ready.", hold_id=held["hold_id"])
        self.sink.side_effect = ValueError("channel rejected delivery")
        await self.due()
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["spoken"][-1]["delivery"], "failed")
        self.assertEqual(ledger["held"], [held])

    def test_legacy_held_source_id_is_cleared_on_load(self):
        held = {"recipient": "api:Alice", "reason": "In a meeting", "status": "open", "source_id": 5}
        spoken = {"recipient": "api:Bob", "source_id": 5}
        self.loop.ledger_file.write_text(json.dumps({"held": [held], "spoken": [spoken]}), encoding="utf-8")
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["held"], [{**held, "source_id": None, "hold_id": 1}])
        self.assertEqual(ledger["spoken"], [spoken])

    async def test_result_receipt_survives_restart_and_spontaneous_speak_keeps_receipts_clean(self):
        from xagent.core.runtime.task_receipts import DeliveryRejectedError, DeliveryUncertainError

        contact = ContactEntry("api", "alice", {"user_id": "alice"}, "")
        delivery = SubconsciousDelivery("result", contact, datetime.now())
        for outcome in (DeliveryUncertainError("ack lost"), DeliveryRejectedError("offline")):
            sink = AsyncMock(side_effect=outcome)
            agent = Agent(client=object(), workspace=self.tmp.name)
            stored = await agent.message_storage.add_messages(
                Message(role=RoleType.ENVIRONMENT, content="result", channel="api", recipient_id="alice"))
            source = stored[0].metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY]
            loop = SubconsciousLoop(agent, workspace=Path(self.tmp.name), delivery_sink=sink)
            loop._source_ids.add(source)
            with self.assertRaises(type(outcome)):
                await loop._deliver_once(delivery, loop._request_version(), source)
            sink.side_effect = None
            restarted = SubconsciousLoop(
                Agent(client=object(), workspace=self.tmp.name),
                workspace=Path(self.tmp.name),
                delivery_sink=sink,
            )
            restarted._source_ids.add(source)
            status = await restarted._deliver_once(delivery, restarted._request_version(), source)
            self.assertEqual(status, "already_attempted" if isinstance(outcome, DeliveryUncertainError) else "sent")
            self.assertEqual(sink.await_count, 1 if isinstance(outcome, DeliveryUncertainError) else 2)

        # Spontaneous outreach (source_id=None) must not write random dead UUID rows to proactive_receipts.
        clean_dir = Path(self.tmp.name) / "spontaneous"
        clean_agent = Agent(client=object(), workspace=clean_dir)
        clean_sink = AsyncMock()
        clean_loop = SubconsciousLoop(clean_agent, workspace=clean_dir, delivery_sink=clean_sink)
        status = await clean_loop._deliver_once(delivery, clean_loop._request_version(), None)
        self.assertEqual(status, "sent")
        with sqlite3.connect(clean_agent.message_storage.path) as conn:
            rows = conn.execute("SELECT * FROM proactive_receipts").fetchall()
        self.assertEqual(rows, [])

    async def test_real_context_and_history_survive_restart(self):
        agent = Agent(client=object(), workspace=self.tmp.name)
        calls = []

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                yield ModelStreamEvent(
                    type="text",
                    delta=json.dumps(_speak_decision("api:Alice", "A useful update")),
                )

        agent.model_client = Client()

        async def sink(delivery):
            await persist_subconscious_delivery(agent, delivery, channel="api", recipient_id="Alice")

        for _ in range(2):
            loop = SubconsciousLoop(
                agent,
                workspace=Path(self.tmp.name),
                interval_seconds=60,
                delivery_sink=sink,
                deliverable_channels={"api"},
            )
            loop.record_interaction("api", "Alice", {"user_id": "Alice", "sender_name": "Alice"})
            loop._next_think_at = 0
            await loop.maybe_think()

        history = await agent.message_storage.get_messages()
        self.assertEqual([m.content for m in history], ["A useful update", "A useful update"])
        self.assertIn("api:Alice", json.dumps(calls[0]["messages"]))
        self.assertEqual(calls[0]["tool_specs"], [])
        # Second run (after restart) sees the first spoken message in <subconscious_ledger>.
        second_ledger_msg = next(m["content"] for m in calls[1]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn("A useful update", second_ledger_msg)

    async def test_delta_tracking_echo_reconciliation_and_scheduled_task_exclusion(self):
        tz = timezone(timedelta(hours=8))
        clock = [datetime(2026, 11, 28, 14, 0, tzinfo=tz)]
        agent = Agent(client=object(), workspace=self.tmp.name)
        stored = await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Tell me when build finishes.",
                timestamp=clock[0].timestamp() - 300,
            )
        )
        first_cursor = stored[0].metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY]
        calls = []
        responses = [
            _speak_decision("api:alice", "Build finished", source_id=first_cursor),
            _quiet_decision(),
            _quiet_decision(),
        ]

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                payload = responses.pop(0)
                yield ModelStreamEvent(type="text", delta=json.dumps(payload))

        agent.model_client = Client()

        async def sink(delivery):
            await persist_subconscious_delivery(
                agent,
                delivery,
                channel=delivery.recipient.channel,
                recipient_id=delivery.recipient.user_id,
            )

        loop = SubconsciousLoop(
            agent,
            workspace=Path(self.tmp.name),
            interval_seconds=60,
            delivery_sink=sink,
            deliverable_channels={"api"},
            now_provider=lambda: clock[0],
        )
        loop.record_interaction("api", "alice", {"user_id": "alice", "sender_name": "Alice"})

        loop._next_think_at = 0
        await loop.maybe_think()
        self.assertIn(
            "New external events in view: 1.",
            calls[0]["messages"][-3]["content"],
        )

        # Scheduled automation running for alice must NOT count as alice replying to proactive message.
        clock[0] = datetime(2026, 11, 28, 14, 30, tzinfo=tz)
        await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Task: daily digest",
                timestamp=clock[0].timestamp() - 60,
                metadata={INBOX_KIND_METADATA_KEY: "scheduled_turn", "source": "scheduled_task"},
            )
        )
        loop._next_think_at = 0
        await loop.maybe_think()
        second_ledger = next(m["content"] for m in calls[1]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn("no_reply_yet (30m elapsed)", second_ledger)
        self.assertEqual(calls[1]["messages"][-1]["name"], AgentConfig.CURRENT_TASK_NAME)
        self.assertNotIn("Last reflection:", calls[1]["messages"][-3]["content"])
        sources_payload = json.loads(calls[1]["messages"][-3]["content"].split("\n", 2)[2])
        self.assertEqual(sources_payload[0]["notified"], ["api:alice"])

        # Real reply from alice reconciles spoken echo to replied with latency and excerpt.
        await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Awesome, deploying now!",
                timestamp=datetime(2026, 11, 28, 14, 34, tzinfo=tz).timestamp(),
            )
        )
        clock[0] = datetime(2026, 11, 28, 15, 0, tzinfo=tz)
        loop._next_think_at = 0
        await loop.maybe_think()
        third_ledger = next(m["content"] for m in calls[2]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn('replied after 34m ("Awesome, deploying now!")', third_ledger)
        recipients_payload = json.loads(calls[2]["messages"][-2]["content"].split("\n", 1)[1])
        alice_entry = next(r for r in recipients_payload if r["recipient"] == "api:alice")
        self.assertIn("(replied)", alice_entry["last_proactive"])

    async def test_hold_hindsight_lifecycle_and_200_plus_silent_cycles_visibility(self):
        tz = timezone(timedelta(hours=8))
        clock = [datetime(2026, 11, 28, 2, 30, tzinfo=tz)]
        agent = Agent(client=object(), workspace=self.tmp.name)
        await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Excited about my pottery class this afternoon!",
                timestamp=datetime(2026, 11, 27, 13, 0, tzinfo=tz).timestamp(),
            )
        )
        calls = []
        plan = (
            [_hold_decision("Ask how pottery class went; holding back at 02:30", recipient="api:alice")]
            + [_hold_decision("Ask how pottery class went; holding back at 02:30", recipient="api:alice")]
            + [_quiet_decision() for _ in range(205)]
            + [_speak_decision("api:alice", "How did your pottery class go?")]
            + [_quiet_decision()]
        )

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                yield ModelStreamEvent(type="text", delta=json.dumps(plan.pop(0)))

        agent.model_client = Client()

        async def sink(delivery):
            await persist_subconscious_delivery(
                agent,
                delivery,
                channel=delivery.recipient.channel,
                recipient_id=delivery.recipient.user_id,
            )

        loop = SubconsciousLoop(
            agent,
            workspace=Path(self.tmp.name),
            interval_seconds=60,
            delivery_sink=sink,
            deliverable_channels={"api"},
            now_provider=lambda: clock[0],
        )
        loop.record_interaction("api", "alice", {"user_id": "alice", "sender_name": "Alice"})

        # Cycle 1 & 2: duplicate open hold is deduplicated; silent counter increments.
        for step in range(207):
            loop._next_think_at = 0
            await loop.maybe_think()
            clock[0] = clock[0] + timedelta(minutes=2)

        ledger_before_speak = load_ledger(loop.ledger_file)
        self.assertEqual(len(ledger_before_speak["held"]), 1)
        self.assertEqual(ledger_before_speak["held"][0]["status"], "open")
        self.assertEqual(ledger_before_speak["consecutive_silent_cycles"], 207)

        # The open hold is still available after a long quiet period.
        plan[0]["hold_id"] = ledger_before_speak["held"][0]["hold_id"]
        loop._next_think_at = 0
        await loop.maybe_think()
        pre_speak_ledger_prompt = next(
            m["content"] for m in calls[-1]["messages"] if m.get("name") == "subconscious_ledger"
        )
        self.assertNotIn("consecutive silent cycles", pre_speak_ledger_prompt)
        self.assertNotIn("Cycle ledger", pre_speak_ledger_prompt)
        self.assertIn("awaiting follow-up (", pre_speak_ledger_prompt)

        ledger_after_speak = load_ledger(loop.ledger_file)
        self.assertEqual(ledger_after_speak["consecutive_silent_cycles"], 0)
        self.assertEqual(ledger_after_speak["held"][0]["status"], "followed_up")

        # Next cycle sees held item resolved as followed_up.
        clock[0] = clock[0] + timedelta(minutes=30)
        loop._next_think_at = 0
        await loop.maybe_think()
        post_speak_prompt = next(
            m["content"] for m in calls[-1]["messages"] if m.get("name") == "subconscious_ledger"
        )
        self.assertIn("followed_up after", post_speak_prompt)

    async def test_held_item_marks_person_spoke_first_when_contact_messages_before_followup(self):
        tz = timezone(timedelta(hours=8))
        clock = [datetime(2026, 11, 28, 15, 0, tzinfo=tz)]
        agent = Agent(client=object(), workspace=self.tmp.name)
        calls = []
        responses = [
            _hold_decision("Casual check-in held during Alice's 14:00-16:00 meeting", recipient="api:alice"),
            _quiet_decision(),
        ]

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                yield ModelStreamEvent(type="text", delta=json.dumps(responses.pop(0)))

        agent.model_client = Client()
        loop = SubconsciousLoop(
            agent,
            workspace=Path(self.tmp.name),
            interval_seconds=60,
            deliverable_channels={"api"},
            now_provider=lambda: clock[0],
        )
        loop.record_interaction("api", "alice", {"user_id": "alice", "sender_name": "Alice"})

        loop._next_think_at = 0
        await loop.maybe_think()

        await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="api",
                content="Meeting wrapped early! What's up?",
                timestamp=datetime(2026, 11, 28, 15, 45, tzinfo=tz).timestamp(),
            )
        )
        clock[0] = datetime(2026, 11, 28, 16, 0, tzinfo=tz)
        loop._next_think_at = 0
        await loop.maybe_think()

        ledger_text = next(m["content"] for m in calls[1]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn('person_spoke_first after 45m ("Meeting wrapped early! What\'s up?")', ledger_text)

    async def test_unavailable_delivery_keeps_cursor_unadvanced_and_records_not_delivered(self):
        tz = timezone(timedelta(hours=8))
        clock = [datetime(2026, 11, 28, 16, 0, tzinfo=tz)]
        agent = Agent(client=object(), workspace=self.tmp.name)
        await agent.message_storage.add_messages(
            Message(
                role=RoleType.USER,
                sender_id="alice",
                channel="weixin",
                content="Let me know once the scan completes.",
                timestamp=clock[0].timestamp() - 120,
            )
        )
        reachable = [True]
        calls = []
        responses = [
            _speak_decision("weixin:alice", "Scan completed!"),
            _quiet_decision(),
        ]

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                # Flip reachability mid-flight after generation to simulate context_token expiry.
                reachable[0] = False
                yield ModelStreamEvent(type="text", delta=json.dumps(responses.pop(0)))

        agent.model_client = Client()
        loop = SubconsciousLoop(
            agent,
            workspace=Path(self.tmp.name),
            interval_seconds=60,
            delivery_sink=AsyncMock(),
            deliverable_channels={"weixin"},
            contact_deliverable=lambda _c: reachable[0],
            now_provider=lambda: clock[0],
        )
        loop.record_interaction("weixin", "alice", {"user_id": "alice", "sender_name": "Alice"})

        loop._next_think_at = 0
        await loop.maybe_think()
        ledger = load_ledger(loop.ledger_file)
        self.assertEqual(ledger["spoken"][-1]["delivery"], "unavailable")
        self.assertEqual(ledger["last_seen_cursor"], 0)

        reachable[0] = True
        clock[0] = clock[0] + timedelta(minutes=30)
        loop._next_think_at = 0
        await loop.maybe_think()
        second_ledger_text = next(m["content"] for m in calls[1]["messages"] if m.get("name") == "subconscious_ledger")
        self.assertIn("not_delivered (unavailable)", second_ledger_text)
        second_sources = json.loads(calls[1]["messages"][-3]["content"].split("\n", 2)[2])
        self.assertTrue(second_sources[0]["new"])

    async def test_quiet_period_associative_drift_surfaces_older_notes_and_people(self):
        agent = Agent(client=object(), workspace=self.tmp.name)
        await agent.note_store.write(Note(
            id="202605010900",
            title="Raft election timeout tuning",
            body="Jitter prevents split votes on lossy links.",
            keys=("raft",),
            links=("202604101200",),
        ))
        await agent.note_store.write(Note(
            id="202604101200",
            title="Clock drift on edge nodes",
            body="Monotonic clocks still skew across suspend cycles.",
            keys=("ntp-skew",),
        ))
        await agent.note_store.write(Note(
            id="202603011800",
            title="Rainy Sunday tea shop",
            body="Quiet corner table near the window.",
            keys=("oolong-tea",),
        ))
        await agent.relationship_store.write_card(
            RelationshipCard(key="api:alice", display_name="Alice", body="Working together on consensus.")
        )
        await agent.relationship_store.write_card(
            RelationshipCard(key="weixin:old_friend", display_name="Lin", body="Talked about photography in spring.")
        )
        await agent.message_storage.add_messages(
            Message(role=RoleType.USER, sender_id="alice", channel="api", content="Let us check raft timeouts.")
        )

        calls = []

        class Client:
            async def model_turn_events(inner, **kwargs):
                calls.append(kwargs)
                yield ModelStreamEvent(type="text", delta=json.dumps(_quiet_decision()))

        agent.model_client = Client()
        loop = SubconsciousLoop(agent, workspace=Path(self.tmp.name), interval_seconds=60, deliverable_channels={"api"})
        loop.record_interaction("api", "alice", {"user_id": "alice", "sender_name": "Alice"})

        loop._next_think_at = 0
        await loop.maybe_think()
        initial_nb = next(m["content"] for m in calls[0]["messages"] if m.get("name") == AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME)
        initial_rel = next(m["content"] for m in calls[0]["messages"] if m.get("name") == AgentConfig.SUBCONSCIOUS_RELATIONSHIPS_NAME)
        self.assertIn("(notes:202605010900)", initial_nb)
        self.assertNotIn("[Passing association from earlier notes]", initial_nb)
        self.assertNotIn("weixin:old_friend", initial_rel)

        loop._next_think_at = 0
        await loop.maybe_think()
        quiet_nb_1 = next(m["content"] for m in calls[1]["messages"] if m.get("name") == AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME)
        quiet_rel_1 = next(m["content"] for m in calls[1]["messages"] if m.get("name") == AgentConfig.SUBCONSCIOUS_RELATIONSHIPS_NAME)
        self.assertIn("[Passing association from earlier notes]", quiet_nb_1)
        self.assertIn("(notes:202604101200) Clock drift on edge nodes", quiet_nb_1)
        self.assertIn("[Passing recollection of someone you know]", quiet_rel_1)
        self.assertIn("weixin:old_friend", quiet_rel_1)

        await agent.note_store.delete("202604101200")
        loop._next_think_at = 0
        await loop.maybe_think()
        quiet_nb_2 = next(m["content"] for m in calls[2]["messages"] if m.get("name") == AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME)
        self.assertIn("(notes:202603011800) Rainy Sunday tea shop", quiet_nb_2)
