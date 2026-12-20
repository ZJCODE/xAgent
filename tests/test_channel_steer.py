"""Busy-message behavior for Web's API socket, WeChat, and the CLI."""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from xagent.components.message import MessageStorage
from xagent.core.agent import Agent
from xagent.core.working_context import WorkingContextCompactor, WorkingContextStore, WorkingContextView
from xagent.core.handlers.model import ChatToolCall, ModelStreamEvent
from xagent.core.inbox import InboxKind
from xagent.core.runtime.client import RuntimeClient
from xagent.core.runtime.host import RuntimeHost
from xagent.core.runtime.tasks import ScheduledDeliveryContext, run_scheduled_turn
from xagent.integrations.api.chat_service import ChatService
from xagent.integrations.api.config import ChatLimits
from xagent.integrations.weixin.adapter import WeixinAdapter
from xagent.integrations.weixin.config import WeixinAdapterConfig
from xagent.integrations.weixin.state import ReplyReceipt, WeixinCredentials, WeixinStateStore
from xagent.interfaces.cli.chat import AgentCLI
from xagent.interfaces.server import AgentHTTPServer
from xagent.interfaces.server.models import AgentInput
from xagent.interfaces.web.proxy import _local_websocket
from tests.test_agent_chat_flow import InMemoryMessageStorage
from tests.test_agent_inbox import AgentInboxTests, _HoldTextModel
from tests.test_weixin_adapter import _FakeWeixinClient
from tests.test_working_context import _FakeSummarizer


def _build_agent(model):
    storage = InMemoryMessageStorage()
    agent = AgentInboxTests._build_agent(None, storage, model)
    return agent, storage


async def _events(agent, text, **kwargs):
    options = {"user_id": "alice", "channel": "cli"}
    options.update(kwargs)
    return [event async for event in agent.chat_events(user_message=text, **options)]


async def _wait_until(predicate, steps: int = 200):
    for _ in range(steps):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met")


class _ThreadHoldModel(_HoldTextModel):
    """Block the first model call until another thread releases it."""

    def __init__(self):
        super().__init__()
        self.thread_started = threading.Event()
        self.thread_release = threading.Event()

    async def model_turn_events(self, messages, tool_specs, instructions=None, stream=False):
        self.calls.append(messages)
        self.instructions_calls.append(instructions)
        if len(self.calls) == 1:
            self.started.set()
            self.thread_started.set()
            while not self.thread_release.is_set():
                await asyncio.sleep(0.01)
        yield ModelStreamEvent(type="delta", delta="ok")


def _reject_steer(agent):
    async def reject(*_args, **_kwargs):
        return False

    agent.steer = reject


class ApiChannelSteerTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, agent, root: Path) -> ChatService:
        return ChatService(
            agent,
            contacts_file=root / "contacts.json",
            limits=ChatLimits(),
        )

    async def _stream(self, service, text, user_id="alice"):
        data = AgentInput(user_id=user_id, user_message=text, stream=False)
        return [event async for event in service.chat_event_stream(data)]

    async def test_scheduled_context_ends_at_task_input_even_during_history_read(self):
        for disk in (True, False):
            with self.subTest(disk=disk), tempfile.TemporaryDirectory() as root:
                model = _HoldTextModel()
                model.release.set()
                storage = MessageStorage(str(Path(root) / "messages.db")) if disk else InMemoryMessageStorage()
                agent = AgentInboxTests._build_agent(None, storage, model)
                agent.workspace = Path(root)
                await agent.message_handler.store_user_message("PRIOR_TOKEN", "alice", channel="api")
                ready, release = asyncio.Event(), asyncio.Event()
                get_recent = agent.message_handler.get_recent_messages

                async def paused_history(*args, **kwargs):
                    ready.set()
                    await release.wait()
                    return await get_recent(*args, **kwargs)

                agent.message_handler.get_recent_messages = paused_history
                storage.recall_history = AsyncMock(return_value=[])
                context = ScheduledDeliveryContext("api", "alice", metadata={"source": "scheduled_task", "run_id": "r1"})
                job = asyncio.create_task(run_scheduled_turn(agent, SimpleNamespace(content="DAILY_TOKEN"), context))
                try:
                    await asyncio.wait_for(ready.wait(), 2)
                    human = agent.chat_events("HUMAN_TOKEN", user_id="alice", channel="api", event_id="human")
                    self.assertEqual((await anext(human))["type"], "accepted")
                    self.assertEqual((await storage.get_messages())[-1].content, "HUMAN_TOKEN")
                finally:
                    release.set()
                    await asyncio.wait_for(job, 3)
                storage.recall_history.assert_not_awaited()
                events = [event["type"] async for event in human]
                self.assertIn("message_done", events)
                self.assertEqual(events[-1], "done")
                self.assertIn("PRIOR_TOKEN", repr(model.calls[0]))
                self.assertIn("DAILY_TOKEN", repr(model.calls[0]))
                self.assertNotIn("HUMAN_TOKEN", repr(model.calls[0]))
                self.assertIn("HUMAN_TOKEN", repr(model.calls[1]))

    async def test_scheduled_history_limit_applies_before_later_queue_entries(self):
        with tempfile.TemporaryDirectory() as root:
            storage = MessageStorage(str(Path(root) / "messages.db"))
            handler = AgentInboxTests._build_agent(None, storage, _HoldTextModel()).message_handler
            await handler.store_user_message("prior", "alice")
            current = await handler.store_user_message("task", "alice", metadata={"source": "scheduled_task"})
            for n in range(4):
                await handler.store_user_message(f"newer {n}", "alice")
            rows = await handler.get_recent_messages(2, current_message=current)
            self.assertEqual([m.content for m in rows], ["prior", "task"])
            self.assertEqual([m.content for m in await handler.get_recent_messages(2)], ["newer 2", "newer 3"])

    async def test_current_input_survives_missing_history_and_budget_trimming(self):
        with tempfile.TemporaryDirectory() as root:
            storage = MessageStorage(str(Path(root) / "messages.db"))
            agent = AgentInboxTests._build_agent(None, storage, _HoldTextModel())
            handler = agent.message_handler
            covered = await handler.store_user_message("COVERED_BODY", "alice")
            prior = await handler.store_user_message("LARGE_PRIOR" + "x" * 6000, "alice")
            current = await handler.store_user_message("REQUIRED_BODY", "alice")
            agent._working_context_for_turn = AsyncMock(return_value=WorkingContextView(
                "SAFE_SUMMARY", covered.metadata["storage_cursor"],
            ))
            for limit, rows in (("16000", [covered, prior]), ("512", [covered, prior, current.model_copy()])):
                with self.subTest(limit=limit), patch.dict("os.environ", XAGENT_CONTEXT_LIMIT=limit):
                    handler.get_recent_messages = AsyncMock(return_value=rows)
                    metrics = {}
                    *_, inputs = await agent._build_turn_context(handler, current, "alice", metrics=metrics, resumed=True)
                    prompt = repr(inputs)
                    self.assertEqual(prompt.count("REQUIRED_BODY"), 1)
                    self.assertIn("SAFE_SUMMARY", prompt)
                    self.assertNotIn("COVERED_BODY", prompt)
                    self.assertEqual("LARGE_PRIOR" in prompt, limit == "16000")
                    self.assertEqual("history" in metrics["dropped"], limit == "512")

    async def test_cursorless_recovery_deduplicates_only_the_same_scoped_input(self):
        agent, storage = _build_agent(_HoldTextModel())
        handler = agent.message_handler
        ids = {"event_id": "shared", "event_scope": "scope-a", "turn_id": "parent"}
        await handler.store_user_message("OTHER_SCOPE", "bob", metadata={**ids, "event_scope": "scope-b"})
        await handler.store_user_message("OTHER_EVENT", "alice", metadata={**ids, "event_id": "different"})
        current = await handler.store_user_message("ORIGINAL_BODY", "alice", metadata=ids)
        storage.messages[-1] = current.model_copy(deep=True)
        await handler.store_user_message("LATER_BODY", "bob")
        agent._working_context_for_turn = AsyncMock(return_value=WorkingContextView("UNVERIFIED", 1))
        *_, inputs = await agent._build_turn_context(handler, current, "alice", resumed=True)
        prompt = repr(inputs)
        self.assertEqual(prompt.count("ORIGINAL_BODY"), 1)
        self.assertIn("OTHER_SCOPE", prompt)
        self.assertIn("OTHER_EVENT", prompt)
        self.assertNotIn("LATER_BODY", prompt)
        self.assertNotIn("UNVERIFIED", prompt)

    async def test_scheduled_turn_ignores_newer_working_summary(self):
        model = _HoldTextModel()
        model.release.set()
        with tempfile.TemporaryDirectory() as root:
            storage = MessageStorage(str(Path(root) / "messages.db"))
            agent = AgentInboxTests._build_agent(None, storage, model)
            agent.workspace = Path(root)
            agent._working_context_for_turn = AsyncMock(return_value=WorkingContextView("FUTURE_TOKEN", 2))
            context = ScheduledDeliveryContext("api", "alice", metadata={"source": "scheduled_task", "run_id": "r1"})
            await run_scheduled_turn(agent, SimpleNamespace(content="DAILY_TOKEN"), context)
            self.assertNotIn("FUTURE_TOKEN", repr(model.calls[0]))
            self.assertEqual(repr(model.calls[0]).count("DAILY_TOKEN"), 1)

    async def test_compaction_through_scheduled_input_cannot_replace_task_with_summary(self):
        with tempfile.TemporaryDirectory() as root:
            model = _HoldTextModel()
            model.release.set()
            storage = MessageStorage(str(Path(root) / "messages.db"))
            agent = AgentInboxTests._build_agent(None, storage, model)
            agent.workspace = Path(root)
            for i in range(6):
                await agent.message_handler.store_user_message(f"earlier-{i}", "alice", channel="api")
            summarizer = _FakeSummarizer()
            compactor = WorkingContextCompactor(
                store=WorkingContextStore(Path(root) / "summary.json"), message_storage=storage,
                summarizer=summarizer, hot_window=agent.recent_messages,
            )
            agent.working_context_compactor = compactor
            blocked, release = asyncio.Event(), asyncio.Event()
            view = agent._working_context_for_turn

            async def paused_view():
                blocked.set()
                await release.wait()
                return await view()

            agent._working_context_for_turn = paused_view
            context = ScheduledDeliveryContext("api", "alice", metadata={"source": "scheduled_task", "run_id": "r1"})
            job = asyncio.create_task(run_scheduled_turn(agent, SimpleNamespace(content="DAILY_MARKER"), context))
            chats = []
            try:
                await asyncio.wait_for(blocked.wait(), 2)
                cursor = await storage.get_latest_message_cursor()
                for i in range(agent.recent_messages):
                    chat = agent.chat_events(f"HUMAN_MARKER{i}", user_id="bob", channel="api", event_id=f"q{i}")
                    chats.append(chat)
                    self.assertEqual((await anext(chat))["type"], "accepted")
                snapshot = await compactor.ensure_fresh()
                self.assertEqual(snapshot.covers_through_cursor, cursor)
                self.assertIn("DAILY_MARKER", repr(summarizer.calls))
            finally:
                release.set()
                try:
                    await asyncio.wait_for(job, 3)
                finally:
                    await compactor.wait_for_refresh()
                    for chat in chats:
                        await chat.aclose()
            self.assertEqual(len(model.calls), 1)
            prompt = repr((model.calls, model.instructions_calls))
            self.assertEqual(prompt.count("DAILY_MARKER"), 1)
            self.assertNotIn("HUMAN_MARKER", prompt)
            self.assertNotIn(snapshot.summary, prompt)
            self.assertIn("earlier-5", prompt)

    async def test_scheduled_turn_does_not_consume_chat(self):
        model = _HoldTextModel()
        agent, _ = _build_agent(model)
        context = ScheduledDeliveryContext("api", "alice", metadata={"source": "scheduled_task", "run_id": "r1"})
        job = asyncio.create_task(run_scheduled_turn(agent, SimpleNamespace(content="daily brief"), context))
        await asyncio.wait_for(model.started.wait(), 2)
        chat = asyncio.create_task(_events(agent, "separate question", channel="api", event_id="human"))
        try:
            await _wait_until(lambda: agent.inbox.pending_count or chat.done())
            self.assertFalse(agent.inbox.can_steer(
                agent.inbox.current_turn_id, channel="api", user_id="alice", room_name=None,
            ))
        finally:
            model.release.set()
            result, events = await asyncio.gather(job, chat)
        self.assertEqual(result["content"], "ok")
        self.assertEqual(events[0]["type"], "accepted")
        self.assertIn("message_done", [event["type"] for event in events])
        self.assertEqual(len(model.calls), 2)
        self.assertNotIn("separate question", repr(model.calls[0]))
        self.assertIn("separate question", repr(model.calls[1]))

    async def test_web_proxy_only_shares_done_for_the_exact_active_request(self):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        socket = SimpleNamespace(receive=incoming.get, send_json=outgoing.put)
        release = asyncio.Event()
        ids = {"turn_id": "parent", "event_id": "live", "request_id": "r1"}

        async def stream(**kwargs):
            yield {"type": "accepted", **ids}
            await release.wait()
            yield {"type": "done", **ids}

        async def steer(**kwargs):
            keys = {key: kwargs[key] for key in ids}
            return {"event": {"type": "duplicate", "state": "running", **keys}}

        def send(keys):
            payload = {"user_id": "alice", "user_message": "retry", **keys}
            incoming.put_nowait({"type": "websocket.receive", "text": json.dumps(payload)})

        client = SimpleNamespace(chat_events=stream, steer=steer)
        with patch("xagent.interfaces.cli.agent_runtime.ensure_runtime", AsyncMock(return_value=client)):
            proxy = asyncio.create_task(_local_websocket(socket, "chat", Path("."), MagicMock()))
            try:
                async with asyncio.timeout(3):
                    send(ids)
                    self.assertEqual(await outgoing.get(), {"type": "accepted", **ids})
                    for other in (dict(ids, event_id="follow"), dict(ids, request_id="r2")):
                        send(other)
                        self.assertEqual(await outgoing.get(), {"type": "duplicate", "state": "running", **other})
                        self.assertEqual(await outgoing.get(), {"type": "done", **other})
                    send(ids)
                    self.assertEqual(await outgoing.get(), {"type": "duplicate", "state": "running", **ids})
                    release.set()
                    self.assertEqual(await outgoing.get(), {"type": "done", **ids})
                    # The connection is reusable after the previous done.
                    send(ids)
                    self.assertEqual(await outgoing.get(), {"type": "accepted", **ids})
                    self.assertEqual(await outgoing.get(), {"type": "done", **ids})
            finally:
                release.set()
                incoming.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(proxy, 2)

    async def test_same_user_message_is_steered(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            service = self._service(agent, Path(root))
            first = asyncio.create_task(self._stream(service, "hello"))
            await model.started.wait()
            try:
                second = await asyncio.wait_for(self._stream(service, "check the logs"), timeout=1)
            finally:
                model.release.set()
            first_events = await first
        self.assertEqual([event.get("type") for event in second], ["steered", "done"])
        self.assertTrue(second[-1].get("steered"))
        self.assertNotIn("check the logs", repr(model.calls[0]))
        self.assertIn("check the logs", repr(model.calls[-1]))
        self.assertFalse(any(event.get("type") == "steered" for event in first_events))

    async def test_retry_of_running_input_preserves_silent_completion(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def finish_quietly(messages, **kwargs):
            calls.append(messages)
            started.set()
            await release.wait()
            yield ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])

        agent, storage = _build_agent(SimpleNamespace(model_turn_events=finish_quietly))
        with tempfile.TemporaryDirectory() as root:
            agent.workspace = root
            service = self._service(agent, Path(root))
            source = AgentInput(user_id="alice", user_message="Only report changes", event_id="original")
            original = asyncio.create_task(service.run_chat_response(source))
            try:
                await asyncio.wait_for(started.wait(), 2)
                retry = await service.run_chat_response(source.model_copy(update={"request_id": "retry"}))
            finally:
                release.set()
                result = await asyncio.wait_for(original, 2)
            self.assertTrue(retry["duplicate"])
            self.assertEqual(retry["state"], "running")
            self.assertNotIn("steered", retry)
            self.assertEqual(retry["turn_id"], result["turn_id"])
            self.assertEqual(result["output"], "silent")
            self.assertEqual(await service.run_chat_response(source), result)
        self.assertEqual(len(calls), 1)
        self.assertEqual([m.content for m in storage.messages], ["Only report changes"])

    async def test_followup_retries_share_one_receipt_across_concurrency_and_restart(self):
        model = _HoldTextModel()
        agent, storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            agent.workspace = root
            # Identical text with different event IDs represents two genuine inputs.
            message = "Check again"
            original = asyncio.create_task(_events(agent, message, event_id="original"))
            try:
                await asyncio.wait_for(model.started.wait(), 2)
                receipts = await asyncio.gather(*[
                    _events(agent, message, event_id="follow", request_id=f"delivery-{i}") for i in range(4)
                ])
            finally:
                model.release.set()
                result = await asyncio.wait_for(original, 2)
            self.assertEqual(result[-1]["output"], "reply")
            self.assertEqual([e["type"] for e in receipts[0]], ["steered", "done"])
            self.assertTrue(all(r == receipts[0] for r in receipts))
            for event in receipts[0]:
                self.assertEqual(event["event_id"], "follow")
                self.assertEqual(event["turn_id"], result[-1]["turn_id"])
            self.assertEqual(len(model.calls), 2)
            inputs = [m for m in storage.messages if m.role.value == "user"]
            self.assertEqual([m.metadata["event_id"] for m in inputs], ["original", "follow"])
            self.assertTrue(inputs[1].metadata["steer"])
            self.assertEqual(inputs[1].metadata["request_id"], receipts[0][0]["request_id"])
            self.assertEqual(inputs[1].metadata["turn_id"], result[-1]["turn_id"])
            injected = [
                item for item in model.calls[1][len(model.calls[0]):]
                if "<turn_context>" not in str(item.get("content", ""))
            ]
            self.assertEqual([m["content"] for m in injected if m.get("role") == "user"], [message])
            reopened, empty_history = _build_agent(_HoldTextModel())
            reopened.workspace = root
            replay = await asyncio.wait_for(_events(reopened, message, event_id="follow"), 2)
            self.assertEqual(replay, receipts[0])
            self.assertEqual(empty_history.messages, [])
            self.assertEqual(len(await reopened.turn_store.list_records()), 1)

    async def test_runtime_steer_uses_same_keys_as_chat(self):
        model = _HoldTextModel()
        agent, storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            host = RuntimeHost(root)
            host.agent = agent
            client = RuntimeClient(root)
            app = host._create_control_app()
            client._client = lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")
            original = asyncio.create_task(_events(agent, "check", channel="api", event_id="original"))
            try:
                await asyncio.wait_for(model.started.wait(), 2)
                control = dict(turn_id=agent.inbox.current_turn_id, channel="api", user_id="alice")
                retry = await client.steer(**control, content="check", event_id="original")
                self.assertFalse(retry["steered"])
                self.assertEqual(retry["event"]["type"], "duplicate")
                follow = await client.steer(**control, content="also count", event_id="follow", request_id="second")
                replay = await _events(agent, "also count", channel="api", event_id="follow")
                self.assertEqual(follow["event"], replay[0])
                self.assertTrue(follow["steered"])
            finally:
                model.release.set()
                await asyncio.wait_for(original, 2)
        self.assertEqual([m.content for m in storage.messages if m.role.value == "user"], ["check", "also count"])

    async def test_rejected_steer_falls_back_to_the_queue(self):
        model = _HoldTextModel()
        agent, storage = _build_agent(model)
        _reject_steer(agent)
        with tempfile.TemporaryDirectory() as root:
            service = self._service(agent, Path(root))
            first = asyncio.create_task(self._stream(service, "hello"))
            await model.started.wait()
            second = asyncio.create_task(self._stream(service, "still here"))
            await _wait_until(lambda: agent.inbox.pending_count == 1 and not second.done())
            self.assertNotIn("still here", repr(model.calls[0]))
            model.release.set()
            first_events, second_events = await asyncio.gather(first, second)
        self.assertFalse(any(event.get("type") == "steered" for event in [*first_events, *second_events]))
        self.assertIn("still here", repr(model.calls[1]))
        self.assertEqual(storage.messages[1].metadata.get("inbox_kind"), InboxKind.USER_TURN.value)

    async def test_other_user_stays_out_of_the_running_turn(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            service = self._service(agent, Path(root))
            first = asyncio.create_task(self._stream(service, "hello"))
            await model.started.wait()
            other = asyncio.create_task(self._stream(service, "from bob", user_id="bob"))
            await _wait_until(lambda: agent.inbox.pending_count == 1 and not other.done())
            self.assertNotIn("from bob", repr(model.calls[0]))
            model.release.set()
            await asyncio.gather(first, other)
        self.assertEqual(len(model.calls), 2)
        self.assertNotIn("from bob", repr(model.calls[0]))
        self.assertIn("from bob", repr(model.calls[1]))

    async def test_sync_reply_marks_a_steered_message(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            service = self._service(agent, Path(root))
            first = asyncio.create_task(self._stream(service, "hello"))
            await model.started.wait()
            try:
                payload = await service.run_chat_response(AgentInput(
                    user_id="alice", user_message="join in",
                ))
            finally:
                model.release.set()
                await first
        self.assertTrue(payload.get("steered"))
        self.assertEqual(payload.get("reply"), "")
        self.assertIn("join in", repr(model.calls[-1]))


class ApiSocketSteerTests(unittest.TestCase):
    def _server(self, root: str, agent: Agent) -> AgentHTTPServer:
        agent.workspace = root
        agent.config_dir = root
        agent.workspace_dir = Path(root) / "workspace"
        return AgentHTTPServer(agent=agent, config_dir=root)

    def _read_until_turn_done(self, websocket):
        events = []
        while True:
            event = websocket.receive_json()
            events.append(event)
            if event.get("type") == "done" and not event.get("steered"):
                return events

    def test_websocket_steers_a_message_sent_during_the_reply(self):
        model = _ThreadHoldModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            server = self._server(root, agent)
            with TestClient(server.app) as client:
                with client.websocket_connect("/ws/chat") as websocket:
                    websocket.send_json({"user_id": "alice", "user_message": "hello", "stream": False})
                    accepted = websocket.receive_json()
                    self.assertEqual(accepted["type"], "accepted")
                    self.assertTrue(model.thread_started.wait(2))
                    websocket.send_json({
                        "user_id": "alice",
                        "user_message": "check the logs",
                        "stream": False,
                    })
                    steered = websocket.receive_json()
                    done = websocket.receive_json()
                    self.assertEqual(steered["type"], "steered")
                    self.assertEqual(steered["content"], "check the logs")
                    self.assertEqual(done["type"], "done")
                    self.assertTrue(done.get("steered"))
                    self.assertNotIn("check the logs", repr(model.calls[0]))
                    model.thread_release.set()
                    rest = self._read_until_turn_done(websocket)
        self.assertIn("check the logs", repr(model.calls[-1]))
        self.assertTrue(any(event.get("type") == "message_done" for event in rest))

    def test_websocket_retries_of_original_and_followup_during_one_turn(self):
        model = _ThreadHoldModel()
        agent, storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            server = self._server(root, agent)
            with TestClient(server.app) as client, client.websocket_connect("/ws/chat") as ws:
                original = {"user_id": "alice", "user_message": "check", "event_id": "original"}
                follow = {**original, "user_message": "also count", "event_id": "follow"}
                ws.send_json(original)
                parent = ws.receive_json()["turn_id"]
                try:
                    self.assertTrue(model.thread_started.wait(2))
                    ws.send_json(original)
                    duplicate = ws.receive_json()
                    self.assertEqual((duplicate["type"], duplicate["turn_id"]), ("duplicate", parent))
                    for _ in range(2):
                        ws.send_json(follow)
                        ack, done = ws.receive_json(), ws.receive_json()
                        self.assertEqual((ack["type"], ack["event_id"], ack["turn_id"]), ("steered", "follow", parent))
                        self.assertTrue(done["steered"])
                finally:
                    model.thread_release.set()
                self.assertEqual(self._read_until_turn_done(ws)[-1]["output"], "reply")
        self.assertEqual([m.content for m in storage.messages if m.role.value == "user"], ["check", "also count"])
        self.assertEqual(len(model.calls), 2)

    def test_interrupted_followup_retry_ends_only_its_own_event(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        storage = MessageStorage(str(root / "messages.db"))
        follow = {"user_id": "alice", "user_message": "follow", "event_id": "follow", "request_id": "old-request"}

        async def interrupt():
            model = _HoldTextModel()
            agent = AgentInboxTests._build_agent(None, storage, model)
            agent.workspace = root
            parent = asyncio.create_task(_events(agent, "parent", channel="api", event_id="first"))
            try:
                await asyncio.wait_for(model.started.wait(), 2)
                receipt = [event async for event in agent.chat_events(**follow, channel="api")]
                self.assertEqual(receipt[0]["type"], "steered")
                return receipt[0]["turn_id"]
            finally:
                parent.cancel()
                await asyncio.gather(parent, return_exceptions=True)

        previous = asyncio.run(interrupt())
        model = _ThreadHoldModel()
        agent = AgentInboxTests._build_agent(None, storage, model)
        server = self._server(str(root), agent)
        asyncio.run(agent.turn_store.recover())
        retry = {**follow, "request_id": "retry-request"}
        active = {"user_id": "alice", "user_message": "new parent", "event_id": "new", "request_id": "current"}
        prior_ids = {"turn_id": previous, "event_id": "follow", "request_id": "old-request"}
        with TestClient(server.app) as client, client.websocket_connect("/ws/chat") as socket:
            socket.send_json(active)
            accepted = socket.receive_json()
            self.assertNotEqual(accepted["turn_id"], previous)
            try:
                self.assertTrue(model.thread_started.wait(2))
                socket.send_json(retry)
                # Queue a live duplicate as a sentinel. A missing terminal frame
                # now fails an assertion instead of waiting for the held model.
                socket.send_json(active)
                ack = socket.receive_json()
                self.assertEqual(ack, {"type": "duplicate", **prior_ids, "state": "interrupted", "needs_review": True})
                self.assertEqual(socket.receive_json(), {"type": "done", **prior_ids})
                duplicate = socket.receive_json()
                self.assertEqual((duplicate["type"], duplicate["event_id"]), ("duplicate", "new"))
                with client.websocket_connect("/ws/chat") as other:
                    other.send_json(retry)
                    self.assertEqual(other.receive_json(), ack)
                    self.assertEqual(other.receive_json(), {"type": "done", **prior_ids})
            finally:
                model.thread_release.set()
            rest = self._read_until_turn_done(socket)
            self.assertEqual([e["content"] for e in rest if e["type"] == "message_done"], ["ok"])
            self.assertEqual(rest[-1], {"type": "done", "turn_id": accepted["turn_id"],
                                       "event_id": "new", "request_id": "current", "output": "reply"})
        self.assertEqual(len(model.calls), 1)
        self.assertEqual([m.content for m in asyncio.run(storage.get_messages())],
                         ["parent", "follow", "new parent", "ok"])

    def test_retry_on_separate_socket_has_own_done_while_original_stays_active(self):
        model = _ThreadHoldModel()
        agent, _ = _build_agent(model)
        with tempfile.TemporaryDirectory() as root, TestClient(self._server(root, agent).app) as client:
            with client.websocket_connect("/ws/chat") as original:
                payload = {"user_id": "alice", "user_message": "hello", "request_id": "one"}
                original.send_json(payload)
                accepted = original.receive_json()
                try:
                    self.assertTrue(model.thread_started.wait(2))
                    with client.websocket_connect("/ws/chat") as retry:
                        retry.send_json(payload)
                        ack = retry.receive_json()
                        self.assertEqual((ack["type"], ack["state"]), ("duplicate", "running"))
                        self.assertEqual(retry.receive_json(), {**accepted, "type": "done"})
                finally:
                    model.thread_release.set()
                self.assertEqual(self._read_until_turn_done(original)[-1]["output"], "reply")
        self.assertEqual(len(model.calls), 1)

    def test_websocket_rejected_steer_runs_after_the_current_reply(self):
        model = _ThreadHoldModel()
        agent, _storage = _build_agent(model)
        _reject_steer(agent)
        with tempfile.TemporaryDirectory() as root:
            server = self._server(root, agent)
            with TestClient(server.app) as client:
                with client.websocket_connect("/ws/chat") as websocket:
                    websocket.send_json({"user_id": "alice", "user_message": "hello", "stream": False})
                    self.assertEqual(websocket.receive_json()["type"], "accepted")
                    self.assertTrue(model.thread_started.wait(2))
                    websocket.send_json({
                        "user_id": "alice",
                        "user_message": "still here",
                        "stream": False,
                    })
                    model.thread_release.set()
                    first_rest = self._read_until_turn_done(websocket)
                    second_rest = self._read_until_turn_done(websocket)
        self.assertTrue(any(event.get("type") == "message_done" for event in first_rest))
        self.assertEqual(second_rest[0]["type"], "accepted")
        self.assertFalse(any(event.get("type") == "steered" for event in [*first_rest, *second_rest]))
        self.assertIn("still here", repr(model.calls[1]))
        self.assertNotIn("still here", repr(model.calls[0]))

    def test_websocket_keeps_another_user_out_of_the_running_turn(self):
        model = _ThreadHoldModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            server = self._server(root, agent)
            with TestClient(server.app) as client:
                with client.websocket_connect("/ws/chat") as websocket:
                    websocket.send_json({"user_id": "alice", "user_message": "hello", "stream": False})
                    self.assertEqual(websocket.receive_json()["type"], "accepted")
                    self.assertTrue(model.thread_started.wait(2))
                    websocket.send_json({
                        "user_id": "bob",
                        "user_message": "from bob",
                        "stream": False,
                    })
                    model.thread_release.set()
                    self._read_until_turn_done(websocket)
                    second_rest = self._read_until_turn_done(websocket)
        self.assertEqual(second_rest[0]["type"], "accepted")
        self.assertNotIn("from bob", repr(model.calls[0]))
        self.assertIn("from bob", repr(model.calls[1]))

    def test_runtime_client_posts_the_private_steer_route(self):
        client = RuntimeClient.__new__(RuntimeClient)
        response = SimpleNamespace(json=lambda: {"steered": True})
        client.request = AsyncMock(return_value=response)

        async def call():
            result = await client.steer(
                turn_id="turn-1",
                content="join in",
                channel="api",
                user_id="web_user",
            )
            self.assertTrue(result["steered"])

        asyncio.run(call())
        self.assertEqual(client.request.await_args.args[:2], ("POST", "/runtime/turns/steer"))
        self.assertEqual(client.request.await_args.kwargs["json"], {
            "turn_id": "turn-1",
            "content": "join in",
            "channel": "api",
            "user_id": "web_user",
        })


def _weixin_message(message_id, user_id, text):
    return {
        "message_id": message_id,
        "from_user_id": user_id,
        "to_user_id": "bot@im.bot",
        "message_type": 1,
        "context_token": "ctx-owner",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def _weixin_adapter(root, agent, *, owner_only=True):
    state = WeixinStateStore(root)
    credentials = WeixinCredentials(
        token="token",
        base_url="https://example.test",
        account_id="bot@im.bot",
        user_id="owner@im.wechat",
    )
    state.save_credentials(credentials)
    client = _FakeWeixinClient()
    config = WeixinAdapterConfig(
        account_id="bot@im.bot",
        owner_user_id="owner@im.wechat",
        owner_only=owner_only,
        send_typing=False,
        media_enabled=False,
        text_max_chars=2000,
        send_chunk_delay_seconds=0,
    )
    adapter = WeixinAdapter(
        agent=agent,
        config=config,
        runtime_dir=root,
        state_store=state,
        client=client,
    )
    adapter._credentials = credentials
    return adapter, client


def _sent(client):
    return [item["text"] for item in client.sent_text]


_WEIXIN_STEER_NOTICES = ("Added to the current reply.", "I'll handle that next.")
_CLI_STEER_NOTICES = ("Added to the running task.", "Will be handled next.")


def _assert_notices_absent(test, texts):
    for notice in _WEIXIN_STEER_NOTICES:
        test.assertNotIn(notice, texts)


class WeixinChannelSteerTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_sender_and_event_id_on_two_accounts_do_not_merge(self):
        agent, storage = _build_agent(_HoldTextModel())
        with tempfile.TemporaryDirectory() as root:
            agent.workspace = root
            first, client = _weixin_adapter(root, agent)
            second, other = _weixin_adapter(root, agent)
            second._credentials = WeixinCredentials("new", "https://example.test", "other", "owner@im.wechat")
            source = _weixin_message("same", "owner@im.wechat", "first account")
            running = asyncio.create_task(first._process_message(source))
            await asyncio.wait_for(agent.model_client.started.wait(), 2)
            next_chat = asyncio.create_task(second._process_message(dict(source, to_user_id="other",
                item_list=[{"type": 1, "text_item": {"text": "second account"}}])))
            try:
                await _wait_until(lambda: agent.inbox.pending_count or next_chat.done())
                self.assertFalse(next_chat.done())
            finally:
                agent.model_client.release.set()
                await asyncio.gather(running, next_chat)
            self.assertEqual([_sent(client), _sent(other)], [["ok"], ["ok"]])
            self.assertEqual([m.metadata["account_id"] for m in storage.messages if m.role.value == "user"],
                             ["bot@im.bot", "other"])

    async def test_legacy_partial_reply_resumes_only_for_proven_account(self):
        model = _HoldTextModel()
        model.release.set()
        agent, _ = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            agent.workspace = root
            adapter, client = _weixin_adapter(root, agent)
            user = "owner@im.wechat"
            legacy = agent._event_key({"event_id": "old", "event_scope": json.dumps(["weixin", user, None])})
            turn, _ = await agent.turn_store.begin(event_key=legacy, event_id="old", request_id="old")
            await agent.turn_store.update(turn["turn_id"], state="completed", events=[
                {"type": "message_done", "content": "abcdefgh"}, {"type": "done"},
            ])
            receipt = ReplyReceipt(adapter.state_store.root / "replies", "bot@im.bot", user, "old", 4)
            async with receipt.locked():
                await receipt.confirm("old:1:text:1")
            source = _weixin_message("old", user, "retry")
            await adapter._process_message(source)
            self.assertEqual(_sent(client), ["efgh"])
            other, other_client = _weixin_adapter(root, agent)
            other._credentials = WeixinCredentials("new", "https://example.test", "other", user)
            await other._process_message(dict(source, to_user_id="other"))
            self.assertEqual(_sent(other_client), [])
            self.assertEqual(model.calls, [])
            self.assertEqual((await agent.turn_store.get_status())["needs_review"], 1)

    async def test_original_retry_and_followup_replay_with_cold_weixin_cache(self):
        for id_field in ("message_id", "client_id"):
            for with_followup in (False, True):
                with self.subTest(id_field=id_field, with_followup=with_followup), tempfile.TemporaryDirectory() as root:
                    started, release = asyncio.Event(), asyncio.Event()
                    calls = []

                    async def decide(messages, **kwargs):
                        calls.append(messages)
                        if len(calls) == 1:
                            started.set()
                            await release.wait()
                            yield ModelStreamEvent(type="tool_calls", tool_calls=[
                                ChatToolCall("end", "finish_without_reply", "{}"),
                            ])
                        else:
                            yield ModelStreamEvent(type="delta", delta="7")

                    def message(key, text):
                        frame = _weixin_message(key, "owner@im.wechat", text)
                        frame[id_field] = frame.pop("message_id")
                        return frame

                    model = SimpleNamespace(model_turn_events=decide)
                    agent, storage = _build_agent(model)
                    agent.workspace = root
                    adapter, client = _weixin_adapter(root, agent)
                    second, second_client = _weixin_adapter(root, agent)
                    source = message("original", "有变化再告诉我")
                    follow = message("follow", "告诉我数量")
                    running = asyncio.create_task(adapter._process_message(source))
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        await second._process_message(source)
                        if with_followup:
                            await asyncio.gather(adapter._process_message(follow), second._process_message(follow))
                    finally:
                        release.set()
                        await asyncio.wait_for(running, 2)
                    restarted, _ = _build_agent(model)
                    restarted.workspace = root
                    cold, cold_client = _weixin_adapter(root, restarted)
                    await cold._process_message(follow if with_followup else source)
                    self.assertEqual(len(calls), 2 if with_followup else 1)
                    self.assertEqual([m.metadata["event_id"] for m in storage.messages if m.role.value == "user"],
                                     ["original", "follow"] if with_followup else ["original"])
                    self.assertEqual(
                        _sent(client),
                        (["收到，当前任务完成后处理。", "7"] if with_followup else []),
                    )
                    self.assertEqual(_sent(second_client) + _sent(cold_client), [])
                    self.assertFalse(client.sent_items or second_client.sent_items or cold_client.sent_items)

    async def test_same_user_text_joins_the_running_turn(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            adapter, client = _weixin_adapter(root, agent)
            first = asyncio.create_task(adapter._process_message(
                _weixin_message("1", "owner@im.wechat", "hello"),
            ))
            await model.started.wait()
            await adapter._process_message(_weixin_message("2", "owner@im.wechat", "check the logs"))
            _assert_notices_absent(self, _sent(client))
            self.assertIn("收到，当前任务完成后处理。", _sent(client))
            self.assertNotIn("check the logs", repr(model.calls[0]))
            model.release.set()
            await first
        self.assertIn("check the logs", repr(model.calls[-1]))

    async def test_stop_command_requests_abort_for_the_same_weixin_user(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            adapter, client = _weixin_adapter(root, agent)
            first = asyncio.create_task(adapter._process_message(
                _weixin_message("1", "owner@im.wechat", "hello"),
            ))
            await model.started.wait()
            await adapter._process_message(_weixin_message("2", "owner@im.wechat", "/stop"))
            self.assertIn("已请求停止当前任务。", _sent(client))
            model.release.set()
            await first

    async def test_rejected_steer_waits_in_the_queue(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        _reject_steer(agent)
        with tempfile.TemporaryDirectory() as root:
            adapter, client = _weixin_adapter(root, agent)
            first = asyncio.create_task(adapter._process_message(
                _weixin_message("1", "owner@im.wechat", "hello"),
            ))
            await model.started.wait()
            second = asyncio.create_task(adapter._process_message(
                _weixin_message("2", "owner@im.wechat", "still here"),
            ))
            await _wait_until(lambda: agent.inbox.pending_count == 1)
            _assert_notices_absent(self, _sent(client))
            self.assertNotIn("still here", repr(model.calls[0]))
            model.release.set()
            await asyncio.gather(first, second)
        self.assertIn("still here", repr(model.calls[1]))

    async def test_other_user_is_not_injected(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        with tempfile.TemporaryDirectory() as root:
            adapter, client = _weixin_adapter(root, agent, owner_only=False)
            first = asyncio.create_task(adapter._process_message(
                _weixin_message("1", "owner@im.wechat", "hello"),
            ))
            await model.started.wait()
            other = asyncio.create_task(adapter._process_message(
                _weixin_message("2", "bob@im.wechat", "from bob"),
            ))
            await _wait_until(lambda: agent.inbox.pending_count == 1 and not other.done())
            self.assertNotIn("from bob", repr(model.calls[0]))
            _assert_notices_absent(self, _sent(client))
            model.release.set()
            await asyncio.gather(first, other)
        self.assertNotIn("from bob", repr(model.calls[0]))
        self.assertIn("from bob", repr(model.calls[1]))
        _assert_notices_absent(self, _sent(client))


class CliChannelSteerTests(unittest.IsolatedAsyncioTestCase):
    def _cli(self, agent) -> AgentCLI:
        cli = AgentCLI.__new__(AgentCLI)
        cli.agent = agent
        cli.message_storage = SimpleNamespace()
        cli.workspace_dir = None
        cli._live_turn_id = None
        return cli

    async def test_interactive_terminal_joins_the_running_task(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        cli = self._cli(agent)
        ui = MagicMock()
        ui.console = None
        lines = asyncio.Queue()
        await lines.put("hello")
        task = asyncio.create_task(cli._chat_interactive_tty(
            ui,
            user_id="alice",
            stream=False,
            verbose_mode=False,
            lines=lines,
        ))
        await model.started.wait()
        await lines.put("check the logs")
        await _wait_until(lambda: agent.inbox.has_pending_steer())
        self.assertFalse(any(
            call.args and call.args[0] in _CLI_STEER_NOTICES
            for call in ui.print_panel.call_args_list
        ))
        model.release.set()
        await _wait_until(lambda: not agent.inbox.busy and len(model.calls) >= 2)
        await asyncio.sleep(0.05)
        await lines.put("bye")
        await asyncio.wait_for(task, timeout=2)
        self.assertIn("check the logs", repr(model.calls[-1]))
        self.assertNotIn("check the logs", repr(model.calls[0]))

    async def test_a_line_that_cannot_join_is_sent_after_the_reply(self):
        model = _HoldTextModel()
        agent, _storage = _build_agent(model)
        _reject_steer(agent)
        cli = self._cli(agent)
        ui = MagicMock()
        ui.console = None
        lines = asyncio.Queue()
        await lines.put("hello")
        task = asyncio.create_task(cli._chat_interactive_tty(
            ui,
            user_id="alice",
            stream=False,
            verbose_mode=False,
            lines=lines,
        ))
        await model.started.wait()
        await lines.put("still here")
        await _wait_until(lambda: lines.empty())
        self.assertFalse(any(
            call.args and call.args[0] in _CLI_STEER_NOTICES
            for call in ui.print_panel.call_args_list
        ))
        self.assertNotIn("still here", repr(model.calls[0]))
        model.release.set()
        await _wait_until(lambda: len(model.calls) >= 2)
        await lines.put("bye")
        await asyncio.wait_for(task, timeout=2)
        self.assertNotIn("still here", repr(model.calls[0]))
        self.assertIn("still here", repr(model.calls[1]))

    def test_help_documents_the_noninteractive_limit(self):
        cli = AgentCLI.__new__(AgentCLI)
        cli.agent = SimpleNamespace(tools={})
        ui = MagicMock()
        cli._show_terminal_help(ui)
        text = ui.print_panel.call_args.args[0]
        self.assertIn("non-interactive terminal cannot read a line during output", text)
        self.assertIn("joins the running task", text)
