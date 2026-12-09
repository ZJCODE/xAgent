import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from xagent.interfaces.server import AgentHTTPServer
from xagent.interfaces.web.proxy import register_api_proxy
from xagent.schemas import AgentTurnResult


class FakeMessageStorage:
    async def clear_messages(self):
        return None


class BlockingAgent:
    model = "test-model"
    tools = {}

    def __init__(self):
        self.message_storage = FakeMessageStorage()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def __call__(self, **kwargs):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return "ok"


class SlowStreamingAgent:
    model = "test-model"
    tools = {}

    def __init__(self):
        self.message_storage = FakeMessageStorage()

    async def __call__(self, **kwargs):
        return "ok"

    async def chat_events(self, **kwargs):
        yield {"type": "message_start", "message_id": "m1", "phase": "final"}
        yield {"type": "message_delta", "delta": "first", "message_id": "m1", "phase": "final"}
        await asyncio.sleep(1)
        yield {"type": "message_delta", "delta": "late", "message_id": "m1", "phase": "final"}
        yield {"type": "message_done", "message_id": "m1", "phase": "final", "content": "firstlate"}
        yield {"type": "done"}


class FastStreamingAgent:
    model = "test-model"
    tools = {}

    def __init__(self):
        self.message_storage = FakeMessageStorage()

    async def __call__(self, **kwargs):
        return "ok"

    async def chat_events(self, **kwargs):
        stream = bool(kwargs.get("stream"))
        yield {"type": "message_start", "message_id": "m1", "phase": "final"}
        if stream:
            yield {"type": "message_delta", "delta": "hel", "message_id": "m1", "phase": "final"}
            yield {"type": "message_delta", "delta": "lo", "message_id": "m1", "phase": "final"}
        yield {"type": "message_done", "message_id": "m1", "phase": "final", "content": "hello"}
        yield {"type": "done"}


class EventStreamingAgent(FastStreamingAgent):
    async def chat_events(self, **kwargs):
        stream = bool(kwargs.get("stream"))
        yield {"type": "message_start", "message_id": "m1", "phase": "preface"}
        if stream:
            yield {"type": "message_delta", "delta": "checking", "message_id": "m1", "phase": "preface"}
        yield {"type": "message_done", "message_id": "m1", "phase": "preface", "content": "checking"}
        yield {"type": "tool_call", "call_id": "call-1", "name": "run_command"}
        yield {"type": "tool_result", "call_id": "call-1", "name": "run_command"}
        yield {"type": "message_start", "message_id": "m2", "phase": "final"}
        if stream:
            yield {"type": "message_delta", "delta": "done", "message_id": "m2", "phase": "final"}
        yield {"type": "message_done", "message_id": "m2", "phase": "final", "content": "done"}
        yield {"type": "done"}


class FlushTrackingAgent(FastStreamingAgent):
    def __init__(self):
        super().__init__()
        self.flushed = False

    async def flush_memory(self):
        self.flushed = True


class AbortRecordingAgent:
    model = "test-model"
    tools = {}

    def __init__(self):
        self.message_storage = FakeMessageStorage()
        self.busy = False
        self.abort_calls = 0

    def abort(self):
        self.abort_calls += 1
        if not self.busy:
            return False
        self.busy = False
        return True


class ObservingAgent:
    model = "test-model"
    tools = {}

    def __init__(self):
        self.message_storage = FakeMessageStorage()
        self.observed_kwargs = None

    async def __call__(self, **kwargs):
        return "ok"

    async def observe(self, **kwargs):
        self.observed_kwargs = kwargs
        return AgentTurnResult(
            kind="observe",
            replied=False,
            reply=None,
            event_id=123.0,
            event_type=kwargs.get("event_type"),
            source=kwargs.get("source"),
        )


class AgentHTTPServerLimitTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, server):
        transport = httpx.ASGITransport(app=server.app)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def test_chat_rejects_when_queue_timeout_expires(self):
        agent = BlockingAgent()
        server = AgentHTTPServer(
            agent=agent,
            max_concurrent_chats=1,
            chat_queue_timeout=0.05,
            chat_timeout=1.0,
        )

        async with await self._client(server) as client:
            first = asyncio.create_task(client.post("/chat", json={
                "user_id": "alice",
                "user_message": "hold the slot",
            }))
            await asyncio.wait_for(agent.started.wait(), timeout=1.0)

            second = await client.post("/chat", json={
                "user_id": "bob",
                "user_message": "should be rejected",
            })

            agent.release.set()
            first_response = await first

        self.assertEqual(second.status_code, 429)
        self.assertIn("Too many concurrent chat requests", second.json()["detail"])
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(first_response.json(), {"reply": "ok"})

    async def test_chat_timeout_returns_gateway_timeout(self):
        agent = BlockingAgent()
        server = AgentHTTPServer(
            agent=agent,
            max_concurrent_chats=1,
            chat_queue_timeout=1.0,
            chat_timeout=0.05,
        )

        async with await self._client(server) as client:
            response = await client.post("/chat", json={
                "user_id": "alice",
                "user_message": "timeout please",
            })

        self.assertEqual(response.status_code, 504)
        detail = response.json()["detail"]
        self.assertIn("Agent chat timed out.", detail)
        self.assertIn("error_id=", detail)
        self.assertTrue(agent.cancelled)

    async def test_chat_rejects_stream_field(self):
        server = AgentHTTPServer(agent=FastStreamingAgent())

        async with await self._client(server) as client:
            response = await client.post("/chat", json={
                "user_id": "alice",
                "user_message": "old stream field",
                "stream": True,
            })

        self.assertEqual(response.status_code, 422)

    async def test_chat_is_final_only_http_json(self):
        server = AgentHTTPServer(agent=EventStreamingAgent())
        async with await self._client(server) as client:
            response = await client.post("/chat", json={
                "user_id": "alice",
                "user_message": "where are we",
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"reply": "done"})

    async def test_public_and_local_chat_retries_keep_identifiers_and_reply_contracts(self):
        calls = []

        class RecordingAgent(FastStreamingAgent):
            async def chat_events(self, **kwargs):
                calls.append((kwargs["request_id"], kwargs["event_id"]))
                yield {"type": "accepted", "event_id": kwargs["event_id"], "request_id": kwargs["request_id"]}
                yield {"type": "message_done", "phase": "final", "content": "reply",
                       "attachments": [{"path": "a.txt", "kind": "file"}]}
                yield {"type": "message_done", "phase": "preface", "content": "later"}

        agent = RecordingAgent()
        public = AgentHTTPServer(agent=agent).app
        local = FastAPI()
        with TemporaryDirectory() as tmp:
            register_api_proxy(local, resolve_api_url=lambda: "", resolve_runtime_root=lambda: Path(tmp))
            with patch("xagent.interfaces.cli.agent_runtime.ensure_runtime", return_value=agent):
                for app in (public, local):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        for ids in ({"request_id": "r"}, {"request_id": "r", "event_id": "e"}):
                            expected_id = ids.get("event_id", "r")
                            for _ in range(2):
                                result = await client.post("/chat", json={"user_id": "u", "user_message": "hi", **ids})
                                self.assertEqual(result.status_code, 200)
                                reply = result.json()
                                self.assertEqual(calls[-1], ("r", expected_id))
                                self.assertEqual(reply["event_id"], expected_id)
                                self.assertEqual(reply["request_id"], "r")
                                if app is public:
                                    self.assertEqual(reply["reply"], "reply")
                                    self.assertEqual(reply["attachments"][0]["path"], "a.txt")
                                else:
                                    self.assertEqual(reply["reply"], "later")
                                    self.assertNotIn("attachments", reply)

    async def test_observe_endpoint_returns_ingestion_result(self):
        agent = ObservingAgent()
        server = AgentHTTPServer(agent=agent)

        async with await self._client(server) as client:
            response = await client.post("/observe", json={
                "context": "看到有人靠近门口。",
                "source": "camera",
                "event_type": "presence",
                "metadata": {"memory_policy": "always"},
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "kind": "observe",
            "replied": False,
            "reply": None,
            "event_id": 123.0,
            "event_type": "presence",
            "source": "camera",
        })
        self.assertEqual(agent.observed_kwargs["context"], "看到有人靠近门口。")
        self.assertEqual(agent.observed_kwargs["metadata"], {"memory_policy": "always"})

    async def test_chat_stop_asks_the_agent_to_abort(self):
        agent = AbortRecordingAgent()
        agent.busy = True
        server = AgentHTTPServer(agent=agent)

        async with await self._client(server) as client:
            self.assertEqual((await client.post("/chat/stop")).status_code, 422)
            response = await client.post("/chat/stop", json={"turn_id": "test-turn"})
            idle = await client.post("/chat/stop", json={"turn_id": "test-turn"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"stopped": True})
        self.assertEqual(idle.status_code, 200)
        self.assertEqual(idle.json(), {"stopped": False})
        self.assertEqual(agent.abort_calls, 2)


class AgentWebSocketServerTests(unittest.TestCase):
    def test_http_lifespan_leaves_shared_background_work_to_runtime_host(self):
        class FakeHeartbeat:
            interval_seconds = 300

            def __init__(self):
                self.started = False
                self.stopped = False

            async def start(self):
                self.started = True

            async def stop(self):
                self.stopped = True

        agent = FlushTrackingAgent()
        heartbeat = FakeHeartbeat()
        server = AgentHTTPServer(agent=agent)

        with patch("xagent.core.runtime.create_runtime_heartbeat", return_value=heartbeat) as factory:
            with TestClient(server.app):
                pass

        factory.assert_not_called()
        self.assertFalse(heartbeat.started)
        self.assertFalse(heartbeat.stopped)
        self.assertFalse(agent.flushed)

    def test_websocket_chat_stream_false_returns_done_boundaries(self):
        server = AgentHTTPServer(agent=FastStreamingAgent())

        with TestClient(server.app) as client:
            with client.websocket_connect("/ws/chat") as websocket:
                websocket.send_json({
                    "user_id": "alice",
                    "user_message": "hello",
                    "stream": False,
                })

                self.assertEqual(websocket.receive_json(), {
                    "type": "message_start",
                    "message_id": "m1",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_done",
                    "message_id": "m1",
                    "phase": "final",
                    "content": "hello",
                })
                self.assertEqual(websocket.receive_json(), {"type": "done"})

    def test_websocket_chat_stream_true_emits_deltas_and_done(self):
        server = AgentHTTPServer(agent=FastStreamingAgent())

        with TestClient(server.app) as client:
            with client.websocket_connect("/ws/chat") as websocket:
                websocket.send_json({
                    "user_id": "alice",
                    "user_message": "stream please",
                    "stream": True,
                })

                self.assertEqual(websocket.receive_json(), {
                    "type": "message_start",
                    "message_id": "m1",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_delta",
                    "delta": "hel",
                    "message_id": "m1",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_delta",
                    "delta": "lo",
                    "message_id": "m1",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_done",
                    "message_id": "m1",
                    "phase": "final",
                    "content": "hello",
                })
                self.assertEqual(websocket.receive_json(), {"type": "done"})

    def test_websocket_chat_emits_structured_events(self):
        server = AgentHTTPServer(agent=EventStreamingAgent())

        with TestClient(server.app) as client:
            with client.websocket_connect("/ws/chat") as websocket:
                websocket.send_json({
                    "user_id": "alice",
                    "user_message": "where are we",
                    "stream": True,
                })

                self.assertEqual(websocket.receive_json(), {
                    "type": "message_start",
                    "message_id": "m1",
                    "phase": "preface",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_delta",
                    "delta": "checking",
                    "message_id": "m1",
                    "phase": "preface",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_done",
                    "message_id": "m1",
                    "phase": "preface",
                    "content": "checking",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "tool_call",
                    "call_id": "call-1",
                    "name": "run_command",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "tool_result",
                    "call_id": "call-1",
                    "name": "run_command",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_start",
                    "message_id": "m2",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_delta",
                    "delta": "done",
                    "message_id": "m2",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_done",
                    "message_id": "m2",
                    "phase": "final",
                    "content": "done",
                })
                self.assertEqual(websocket.receive_json(), {"type": "done"})

    def test_websocket_chat_timeout_emits_error_and_done(self):
        server = AgentHTTPServer(
            agent=SlowStreamingAgent(),
            max_concurrent_chats=1,
            chat_queue_timeout=1.0,
            chat_timeout=0.05,
        )

        with TestClient(server.app) as client:
            with client.websocket_connect("/ws/chat") as websocket:
                websocket.send_json({
                    "user_id": "alice",
                    "user_message": "stream timeout",
                    "stream": True,
                })

                self.assertEqual(websocket.receive_json(), {
                    "type": "message_start",
                    "message_id": "m1",
                    "phase": "final",
                })
                self.assertEqual(websocket.receive_json(), {
                    "type": "message_delta",
                    "delta": "first",
                    "message_id": "m1",
                    "phase": "final",
                })
                error_event = websocket.receive_json()
                self.assertEqual(error_event["type"], "error")
                self.assertEqual(error_event["status_code"], 504)
                self.assertEqual(error_event["error_code"], "timeout")
                self.assertIn("Agent chat timed out.", error_event["error"])
                self.assertIn("error_id=", error_event["error"])
                self.assertEqual(
                    error_event["error_id"],
                    error_event["error"].rsplit("error_id=", 1)[-1].rstrip(")"),
                )
                self.assertEqual(websocket.receive_json(), {"type": "done"})

    def test_websocket_observe_returns_result_and_done(self):
        agent = ObservingAgent()
        server = AgentHTTPServer(agent=agent)

        with TestClient(server.app) as client:
            with client.websocket_connect("/ws/observe") as websocket:
                websocket.send_json({
                    "context": "灯开了。",
                    "source": "sensor",
                    "event_type": "light",
                    "metadata": {"room": "study"},
                })

                self.assertEqual(websocket.receive_json(), {
                    "type": "result",
                    "result": {
                        "kind": "observe",
                        "replied": False,
                        "reply": None,
                        "event_id": 123.0,
                        "event_type": "light",
                        "source": "sensor",
                    },
                })
                self.assertEqual(websocket.receive_json(), {"type": "done"})

        self.assertEqual(agent.observed_kwargs["context"], "灯开了。")
        self.assertEqual(agent.observed_kwargs["metadata"], {"room": "study"})


if __name__ == "__main__":
    unittest.main()
