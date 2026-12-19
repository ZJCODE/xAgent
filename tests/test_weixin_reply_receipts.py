"""Replay an actual chat turn through the Weixin DM adapter with a recording transport."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from xagent.integrations.weixin.adapter import _InboundResult
from xagent.integrations.weixin.state import ReplyReceipt

from tests import test_agent_chat_flow as chat
from tests.test_channel_steer import _weixin_adapter, _weixin_message
from tests.test_weixin_media import _FakeMediaClient
from xagent.core.config import ReplyType
from xagent.core.runtime.task_receipts import DeliveryRejectedError
from xagent.tools.artifact_tool import create_send_file_tool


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
            [create_send_file_tool(workspace_dir=str(self.root))],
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
            (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="send_file", arguments='{"path":"report.txt"}')]),
            (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="finish_without_reply", arguments="{}")]),
        ]

    async def test_update_and_final_are_sent_once_each(self):
        adapter, client, media, model = self.adapter([
            (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="send_update", arguments='{"text":"Checking."}')]),
            (ReplyType.SIMPLE_REPLY, "Done."),
        ])
        await adapter._process_message(self.message)
        adapter._dedup.ttl_seconds = 0
        await adapter._process_message(self.message)
        self.assertEqual([msg["text"] for msg in client.sent_text], ["Checking.", "Done."])
        self.assertFalse(media.upload_requests)
        self.assertEqual(len(model.calls), 2)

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

    async def test_cancel_after_transport_entry_retains_intent(self):
        adapter, client, _, _ = self.adapter([(ReplyType.SIMPLE_REPLY, "hello")])
        entered = asyncio.Event()

        async def slow(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        client.send_text_message = AsyncMock(side_effect=slow)
        task = asyncio.create_task(adapter._process_message(self.message))
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        reopened, cold, _, model = self.adapter()
        self.assertIs(await reopened._process_message(self.message), _InboundResult.NEEDS_REVIEW)
        self.assertFalse(cold.sent_text or model.calls)

    async def test_intent_write_failure_blocks_transport_and_allows_safe_retry(self):
        adapter, client, _, model = self.adapter([(ReplyType.SIMPLE_REPLY, "hello")])
        with patch("xagent.integrations.weixin.state.atomic_write_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await adapter._process_message(self.message)
        self.assertFalse(client.sent_text)
        reopened, cold, _, cold_model = self.adapter()
        self.assertIs(await reopened._process_message(self.message), _InboundResult.CONFIRMED)
        self.assertEqual([entry["text"] for entry in cold.sent_text], ["hello"])
        self.assertEqual(len(model.calls), 1)
        self.assertFalse(cold_model.calls)

    async def test_connect_failure_before_send_still_retries(self):
        adapter, client, _, _ = self.adapter([(ReplyType.SIMPLE_REPLY, "hello")],
                                              send_retries=1, send_retry_delay_seconds=0)
        client.send_text_message = AsyncMock(side_effect=[httpx.ConnectTimeout("offline"), {}])
        self.assertIs(await adapter._process_message(self.message), _InboundResult.CONFIRMED)
        self.assertEqual(client.send_text_message.await_count, 2)

    async def test_uncertain_chunk_stops_immediate_and_cold_retries(self):
        adapter, client, _, _ = self.adapter([(ReplyType.SIMPLE_REPLY, "abcdefghijkl")],
                                              text_max_chars=4, send_retries=3, send_retry_delay_seconds=0)
        client.send_text_message = AsyncMock(side_effect=[{}, httpx.ReadTimeout("lost"), {}, {}])
        with self.assertRaises(httpx.ReadTimeout):
            await adapter._process_message(self.message)
        self.assertEqual(client.send_text_message.await_count, 2)
        reopened, cold, _, _ = self.adapter()
        self.assertIs(await reopened._process_message(self.message), _InboundResult.NEEDS_REVIEW)
        self.assertEqual(cold.sent_text, [])

    async def test_confirm_write_failure_does_not_resend_acknowledged_text(self):
        adapter, client, _, _ = self.adapter([(ReplyType.SIMPLE_REPLY, "hello")])
        with patch.object(ReplyReceipt, "confirm", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await adapter._process_message(self.message)
        self.assertEqual(len(client.sent_text), 1)
        reopened, cold, _, _ = self.adapter()
        self.assertIs(await reopened._process_message(self.message), _InboundResult.NEEDS_REVIEW)
        self.assertFalse(cold.sent_text)

    async def test_media_unknown_outcome_blocks_reupload_and_fallback(self):
        for filename in ("report.txt", "image.png"):
            with self.subTest(filename=filename):
                message = _weixin_message(filename, "owner@im.wechat", "Check")
                (self.root / filename).write_bytes(b"test content")
                replies = [
                    (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="send_file", arguments='{"path":"' + filename + '"}')]),
                    (ReplyType.TOOL_CALL, [chat.FakeToolCall(name="finish_without_reply", arguments="{}")]),
                ]
                adapter, client, media, _ = self.adapter(replies, send_retries=0)
                client.send_message_item = AsyncMock(side_effect=httpx.ReadTimeout("unknown"))
                with self.assertRaises(httpx.ReadTimeout):
                    await adapter._process_message(message)
                self.assertEqual(client.send_message_item.await_count, 1)
                self.assertEqual(len(media.upload_requests), 1)
                self.assertFalse(client.sent_text)
                reopened, cold, cold_media, _ = self.adapter()
                self.assertIs(await reopened._process_message(message), _InboundResult.NEEDS_REVIEW)
                self.assertFalse(cold_media.upload_requests or cold.sent_items or cold.sent_text)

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
        completed = ReplyReceipt.completed

        async def observe_replay(receipt):
            replay_ready.set()
            return await completed(receipt)

        sending = asyncio.create_task(first._process_message(self.message))
        try:
            await asyncio.wait_for(started.wait(), 2)
            with patch.object(ReplyReceipt, "completed", observe_replay):
                replay = asyncio.create_task(second._process_message(self.message))
                await asyncio.wait_for(replay_ready.wait(), 2)
        finally:
            release.set()
            await sending
        self.assertIs(await asyncio.wait_for(replay, 2), _InboundResult.CONFIRMED)
        self.assertEqual(first_client.send_text_message.await_count, 1)
        self.assertEqual(second_client.sent_text, [])
        self.assertEqual(len(model.calls), 1)
