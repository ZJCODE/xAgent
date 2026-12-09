"""Consumers retain files when a tool delivery is followed by a text reply."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from tests import test_agent_chat_flow as chat_test
from xagent.integrations.api.adapter import ApiChannelAdapter
from xagent.integrations.api.chat_service import ChatService
from xagent.integrations.api.config import ChatLimits
from xagent.integrations.api.task_dispatch import TaskDispatchService
from xagent.integrations.weixin.adapter import WeixinAdapter
from xagent.interfaces.web.proxy import register_api_proxy
from xagent.tools.artifact_tool import create_attach_artifact_tool


class ArtifactContinuationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.attachments = []
        for name in ("first.txt", "second.txt"):
            (self.root / name).write_text(name)
            self.attachments.append({"kind": "file", "path": name})

    async def events(self, **kwargs):
        yield {"type": "message_done", "phase": "final", "content": "", "attachments": self.attachments[:1]}
        yield {"type": "message_done", "phase": "final", "content": "Both reports are ready."}
        yield {"type": "message_done", "phase": "final", "content": "", "attachments": self.attachments}
        yield {"type": "done"}

    async def test_api_scheduled_result_keeps_text_and_all_attachments(self):
        agent = SimpleNamespace(chat_events=self.events)
        chat = ChatService(agent, contacts_file=self.root / "contacts.json", limits=ChatLimits())
        service = TaskDispatchService(agent, chat=chat, delivery=None)

        task = SimpleNamespace(task_type="agent", name="reports", task_id="reports", content="Send reports",
                               target={}, delivery={}, delivery_channel="api", delivery_user_id="alice")
        result = await service.execute(task)

        self.assertEqual(result["content"], "Both reports are ready.")
        self.assertEqual([attachment["path"] for attachment in result["attachments"]], ["first.txt", "second.txt"])

    async def test_weixin_scheduled_result_keeps_text_and_all_attachments(self):
        adapter = WeixinAdapter.__new__(WeixinAdapter)
        adapter.agent = SimpleNamespace(workspace_dir=self.root, chat_events=self.events)
        task = SimpleNamespace(task_type="agent", content="Send reports", target={}, delivery_user_id="alice", task_id="reports")

        result = await adapter.execute_scheduled_task(task)

        self.assertEqual(result["content"], "Both reports are ready.")
        self.assertEqual([Path(attachment["path"]).name for attachment in result["attachments"]], ["first.txt", "second.txt"])

    async def test_http_response_and_duplicate_request_keep_text_and_all_attachments(self):
        agent = chat_test.AgentChatFlowTests()._build_agent(chat_test.InMemoryMessageStorage(), chat_test.CapturingModelClient([]))
        agent._drive_claimed_turn = self.events
        adapter = ApiChannelAdapter(agent, contacts_file=self.root / "contacts.json", tasks_dir=self.root / "tasks")
        app = FastAPI()
        adapter.register_routes(app)
        request = {"user_message": "Send reports", "user_id": "alice", "event_id": "reports"}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/chat", json=request)
            duplicate = await client.post("/chat", json=request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), duplicate.json())
        self.assertEqual(response.json()["reply"], "Both reports are ready.")
        self.assertEqual([attachment["path"] for attachment in response.json()["attachments"]], ["first.txt", "second.txt"])

    async def test_http_and_local_web_replay_silence_and_attachment_only(self):
        finish = (chat_test.ReplyType.TOOL_CALL, [chat_test.FakeToolCall(name="finish_without_reply", arguments="{}")])
        send_file = (chat_test.ReplyType.TOOL_CALL, [chat_test.FakeToolCall(name="attach_artifact", arguments='{"path":"first.txt"}')])
        model = chat_test.SnapshotModelClient([finish, send_file, finish])
        storage = chat_test.InMemoryMessageStorage()
        agent = chat_test.AgentChatFlowTests()._vision_agent(
            self.root, storage, model, [create_attach_artifact_tool(workspace_dir=str(self.root))]
        )
        api, web = FastAPI(), FastAPI()
        ApiChannelAdapter(agent, contacts_file=self.root / "contacts.json", tasks_dir=self.root / "tasks").register_routes(api)
        register_api_proxy(web, resolve_api_url=lambda: "", resolve_runtime_root=lambda: self.root)
        with patch("xagent.interfaces.cli.agent_runtime.ensure_runtime", new=AsyncMock(return_value=agent)):
            for outcome in ("silent", "reply"):
                responses = []
                for app in (api, web):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        response = await client.post("/chat", json={"user_message": outcome, "user_id": "alice", "event_id": outcome})
                    self.assertEqual(response.status_code, 200)
                    responses.append(response.json())
                self.assertEqual(responses[0], responses[1])
                self.assertEqual(responses[0]["output"], outcome)
                self.assertEqual(responses[0]["reply"], "")
                paths = [a["path"] for a in responses[0].get("attachments", [])]
                self.assertEqual(paths, ["first.txt"] if outcome == "reply" else [])
        self.assertEqual(len(model.calls), 3)
        self.assertEqual([m.content for m in storage.messages], ["silent", "reply", ""])


if __name__ == "__main__":
    unittest.main()
