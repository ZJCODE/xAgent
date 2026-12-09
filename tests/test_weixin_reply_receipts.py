"""Replay an actual chat turn through the Weixin DM adapter with a recording transport."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from tests import test_agent_chat_flow as chat
from tests.test_channel_steer import _weixin_adapter, _weixin_message
from tests.test_weixin_media import _FakeMediaClient
from xagent.core.config import ReplyType
from xagent.core.runtime.task_receipts import DeliveryRejectedError
from xagent.tools.artifact_tool import create_attach_artifact_tool


class WeixinReplyReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.message = _weixin_message("source-1", "owner@im.wechat", "Check")

    def adapter(self, responses=(), **options):
        model = chat.SnapshotModelClient(responses)
        agent = chat.AgentChatFlowTests()._vision_agent(
            self.root, chat.InMemoryMessageStorage(), model,
            [create_attach_artifact_tool(workspace_dir=str(self.root))],
        )
        agent.workspace = self.root
        adapter, client = _weixin_adapter(self.root, agent)
        for key, value in options.items():
            setattr(adapter.config, key, value)
        media = _FakeMediaClient()
        client.get_upload_url = media.get_upload_url
        client.upload_cdn = media.upload_cdn
        client.cdn_base_url = media.cdn_base_url
        return adapter, client, media, model

    def file_reply(self):
        (self.root / "report.txt").write_text("7", encoding="utf-8")
        return [
            (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="attach_artifact", arguments='{"path":"report.txt"}')]),
            (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="finish_without_reply", arguments="{}")]),
        ]

    async def test_successful_text_is_not_sent_after_cache_expiry_or_restart(self):
        adapter, client, _, model = self.adapter([(ReplyType.SIMPLE_REPLY, "abcdefgh")], text_max_chars=4)
        await adapter._process_message(self.message)
        adapter._dedup.ttl_seconds = 0
        await adapter._process_message(self.message)
        self.assertEqual([msg["text"] for msg in client.sent_text], ["abcd", "efgh"])
        self.assertEqual(len(model.calls), 1)
        reopened, cold_client, _, cold_model = self.adapter(send_typing=True)
        await reopened._process_message(self.message)
        self.assertEqual((cold_client.sent_text, cold_client.typing, cold_model.calls), ([], [], []))

    async def test_successful_file_is_not_uploaded_or_sent_after_cache_expiry_or_restart(self):
        adapter, client, media, model = self.adapter(self.file_reply())
        await adapter._process_message(self.message)
        adapter._dedup.ttl_seconds = 0
        await adapter._process_message(self.message)
        self.assertEqual([item["item"]["file_item"]["file_name"] for item in client.sent_items], ["report.txt"])
        self.assertEqual(len(media.upload_requests), 1)
        self.assertEqual(client.sent_text, [])
        self.assertEqual(len(model.calls), 2)
        reopened, cold_client, cold_media, cold_model = self.adapter()
        await reopened._process_message(self.message)
        self.assertEqual((cold_media.upload_requests, cold_client.sent_items, cold_client.sent_text, cold_model.calls),
                         ([], [], [], []))

    async def test_retry_after_restart_sends_only_the_failed_text_chunk(self):
        adapter, client, _, model = self.adapter([(ReplyType.SIMPLE_REPLY, "abcdefgh")], text_max_chars=4)
        client.send_text_message = AsyncMock(side_effect=[{}, {"ret": -2, "errmsg": "rejected"}])
        with self.assertRaises(DeliveryRejectedError):
            await adapter._process_message(self.message)
        attempts = [call.kwargs for call in client.send_text_message.await_args_list]
        self.assertEqual([msg["text"] for msg in attempts], ["abcd", "efgh"])
        self.assertEqual(len(model.calls), 1)

        # The new configuration has a different chunk size. Resume the original split.
        reopened, cold_client, _, cold_model = self.adapter(text_max_chars=2000)
        await reopened._process_message({**self.message, "context_token": "new-context"})
        self.assertEqual([msg["text"] for msg in cold_client.sent_text], ["efgh"])
        self.assertEqual(cold_client.sent_text[0]["client_id"], attempts[1]["client_id"])
        self.assertEqual(cold_client.sent_text[0]["context_token"], "new-context")
        self.assertEqual(cold_model.calls, [])

    async def test_rejected_file_can_be_retried_immediately(self):
        adapter, client, media, model = self.adapter(self.file_reply())
        client.send_message_item = AsyncMock(side_effect=[{"ret": -2, "errmsg": "rejected"}, {}])
        with self.assertRaises(DeliveryRejectedError):
            await adapter._process_message(self.message)
        await adapter._process_message(self.message)
        adapter._dedup.ttl_seconds = 0
        await adapter._process_message(self.message)
        self.assertEqual(len(media.upload_requests), 2)
        self.assertEqual(client.send_message_item.await_count, 2)
        attempts = client.send_message_item.await_args_list
        self.assertEqual(attempts[0].kwargs["client_id"], attempts[1].kwargs["client_id"])
        self.assertEqual(len(client.sent_text), 1)
        self.assertIn("Attachment send failed", client.sent_text[0]["text"])
        self.assertEqual(len(model.calls), 2)

    async def test_retry_after_file_success_does_not_reupload_the_file(self):
        replies = [self.file_reply()[0], (ReplyType.SIMPLE_REPLY, "report complete")]
        adapter, client, media, model = self.adapter(replies)
        client.send_text_message = AsyncMock(return_value={"ret": -2})
        with self.assertRaises(DeliveryRejectedError):
            await adapter._process_message(self.message)
        self.assertEqual(len(media.upload_requests), 1)
        self.assertEqual(len(client.sent_items), 1)
        self.assertEqual(len(model.calls), 2)
        reopened, cold_client, cold_media, cold_model = self.adapter()
        await reopened._process_message(self.message)
        self.assertEqual([msg["text"] for msg in cold_client.sent_text], ["report complete"])
        self.assertEqual((cold_media.upload_requests, cold_client.sent_items, cold_model.calls), ([], [], []))

    async def test_overlapping_replays_share_one_send(self):
        adapter, client, _, model = self.adapter([(ReplyType.SIMPLE_REPLY, "7")])
        client.send_text_message = AsyncMock(return_value={"ret": -2})
        with self.assertRaises(DeliveryRejectedError):
            await adapter._process_message(self.message)
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_send(**kwargs):
            started.set()
            await release.wait()
            return {}

        first, first_client, _, _ = self.adapter()
        first_client.send_text_message = AsyncMock(side_effect=slow_send)
        second, second_client, _, _ = self.adapter()
        replay_ready = asyncio.Event()
        events = second.agent.chat_events

        async def observe_replay(**kwargs):
            async for event in events(**kwargs):
                if event["type"] == "message_done":
                    replay_ready.set()
                yield event

        second.agent.chat_events = observe_replay
        sending = asyncio.create_task(first._process_message(self.message))
        try:
            await asyncio.wait_for(started.wait(), 2)
            replay = asyncio.create_task(second._process_message(self.message))
            await asyncio.wait_for(replay_ready.wait(), 2)
        finally:
            release.set()
            await sending
        await asyncio.wait_for(replay, 2)
        self.assertEqual(first_client.send_text_message.await_count, 1)
        self.assertEqual(second_client.sent_text, [])
        self.assertEqual(len(model.calls), 1)
