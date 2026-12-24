"""Real inbox and tool execution with a deterministic model and local contacts."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from xagent.core.agent import Agent
from xagent.core.handlers.model import ChatToolCall, ModelStreamEvent
from xagent.core.runtime.subconscious import SubconsciousLoop, load_ledger, upsert_contact
from xagent.core.runtime.tasks import list_task_records
from xagent.tools import create_schedule_task_tool, create_send_file_tool
from xagent.utils.tool_decorator import function_tool


def call(name, **args):
    return ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("c1", name, json.dumps(args))])


def decide(action="quiet", recipient=None, text=None):
    return ModelStreamEvent(type="text", delta=json.dumps(dict(
        action=action, recipient=recipient, text=text, source_id=None, hold_id=None,
    )))


class Model:
    def __init__(self):
        self.calls = []
        self.events = []

    async def model_turn_events(self, **options):
        self.calls.append(options)
        yield self.events.pop(0)


class AutonomousTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "workspace"
        self.started = asyncio.Event()
        self.finished = asyncio.Event()

        @function_tool(name="create_report", description="Create a local report")
        async def create_report():
            (self.work / "report.txt").write_text("done")
            return "report written"

        @function_tool(name="wait_for_work", description="Wait for test cancellation")
        async def wait_for_work():
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.finished.set()

        self.agent = Agent(client=object(), workspace=tmp.name, subconscious_tools_enabled=True,
                           tools=[create_report, wait_for_work, create_send_file_tool(workspace_dir=self.work),
                                  create_schedule_task_tool(tasks_dir=str(self.root / "tasks"))])
        self.model = self.agent.model_client = Model()
        self.sink = AsyncMock()
        self.loop = SubconsciousLoop(self.agent, workspace=self.root, delivery_sink=self.sink,
                                     deliverable_channels={"api"})

    async def due(self, *events):
        self.model.events = list(events)
        self.loop._next_think_at = 0
        await self.loop.maybe_think()

    async def test_silent_work_uses_daily_tools_without_fabricating_chat(self):
        await self.due(call("create_report"), decide())
        self.assertEqual((self.work / "report.txt").read_text(), "done")
        self.assertEqual(len(self.model.calls), 2)
        self.assertIn("report written", str(self.model.calls[1]["messages"]))
        self.assertTrue(set(self.agent.tools) <= {s["function"]["name"] for s in self.model.calls[0]["tool_specs"]})
        self.assertEqual(await self.agent.message_handler.get_recent_messages(limit=10), [])
        self.assertFalse(self.agent.inbox.busy)
        self.sink.assert_not_awaited()
        ledger = load_ledger(self.loop.ledger_file)
        self.assertEqual(ledger["cycles"][-1]["outcome"], "quiet")
        self.assertEqual(ledger["activity"][-1]["tools"], [{"name": "create_report", "state": "returned"}])

    async def test_private_wake_can_search_notes_without_claiming_a_user(self):
        await self.due(call("search_memory", source="notes"), call("read_memory", ref="diary:recent"), decide())
        self.assertEqual(len(self.model.calls), 3)
        results = [m["content"] for m in self.model.calls[-1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(results), 2)
        self.assertNotIn("unavailable", str(results))
        self.assertIn("not_found", results[1])

    async def test_files_are_staged_until_speak(self):
        upsert_contact(self.loop.contacts_file, "api", "A", {"user_id": "A"})
        await self.due(call("create_report"), call("send_file", path="report.txt"), decide())
        self.sink.assert_not_awaited()
        await self.due(call("send_file", path="report.txt"), decide("speak", "api:A", "Here"))
        self.sink.assert_awaited_once()
        self.assertEqual(self.sink.await_args.args[0].attachments[0]["path"], "report.txt")
        await self.due(decide("speak", "api:A", "Hi"))
        self.assertEqual(self.sink.await_args.args[0].attachments, [])

    async def test_scheduling_only_to_explicit_reachable_contact(self):
        upsert_contact(self.loop.contacts_file, "api", "A", {"user_id": "A"})
        args = dict(action="create", task_type="message", content="hi", delay_seconds=120)
        await self.due(call("manage_scheduled_tasks", recipient="api:missing", **args),
                       call("manage_scheduled_tasks", recipient="api:A", **args), decide())
        tasks = list_task_records(self.root / "tasks")
        self.assertEqual([t.delivery_user_id for t in tasks], ["A"])
        self.assertNotIn("recipient", self.agent.tools["manage_scheduled_tasks"].tool_spec["function"]["parameters"]["properties"])

    async def test_foreground_cancels_and_drains_before_running(self):
        task = asyncio.create_task(self.due(call("wait_for_work"), call("create_report")))
        await asyncio.wait_for(self.started.wait(), timeout=3)
        inbox = self.agent.inbox
        ticket = inbox.reserve_turn(user_id="A")
        await asyncio.wait_for(inbox.acquire_turn(ticket), timeout=3)
        self.assertTrue(self.finished.is_set())
        inbox.release_turn(ticket)
        await task
        self.assertFalse((self.work / "report.txt").exists())
        self.assertEqual(load_ledger(self.loop.ledger_file)["activity"][-1]["outcome"], "interrupted")
        self.sink.assert_not_awaited()

    async def test_terminal_decision_cannot_run_with_side_effects(self):
        done = call("subconscious_decision", action="quiet", text=None, recipient=None, source_id=None, hold_id=None)
        await self.due(done)
        self.assertEqual(load_ledger(self.loop.ledger_file)["cycles"][-1]["outcome"], "quiet")
        done.tool_calls.extend(call("create_report").tool_calls)
        await self.due(done)
        self.assertFalse((self.work / "report.txt").exists())
        self.sink.assert_not_awaited()

    async def test_idle_and_direct_commands_use_host_permissions(self):
        from xagent.tools import run_command
        with tempfile.TemporaryDirectory() as root:
            agent = Agent(client=object(), workspace=root, tools=[run_command], subconscious_tools_enabled=True)
            agent.model_client = self.model
            self.loop = SubconsciousLoop(agent, workspace=Path(root))
            outside = Path(root) / "outside"
            await self.due(call("run_command", command="echo yes > ../outside"), decide())
            self.assertEqual(outside.read_text().strip(), "yes")
            self.assertIn("workspace_context", {item["name"] for item in self.model.calls[-1]["instructions"]})
            result = await agent.tools["run_command"]("cat outside", working_directory="..")
            self.assertEqual(result["stdout"].strip(), "yes")

    async def test_explicit_silent_finish_and_loop_limit(self):
        await self.due(call("finish_without_reply"))
        self.assertEqual(load_ledger(self.loop.ledger_file)["cycles"][-1]["outcome"], "quiet")
        self.agent.max_agent_loops = 1
        await self.due(call("create_report"), decide("speak", "api:A", "Hi"))
        self.assertEqual(load_ledger(self.loop.ledger_file)["activity"][-1]["outcome"], "failed")
        self.assertEqual(len(self.model.calls), 2)
        self.sink.assert_not_awaited()
