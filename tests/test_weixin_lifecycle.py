"""Reconnect with saved Weixin credentials and cursor, without a QR login."""
import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from pathlib import Path
from types import SimpleNamespace

from tests import test_agent_inbox as fixtures
from xagent.components.message import MessageStorage
from xagent.integrations.weixin.adapter import WeixinAdapter, _InboundResult
from xagent.integrations.weixin.config import WeixinAdapterConfig
from xagent.integrations.weixin.state import WeixinCredentials, WeixinStateStore
from xagent.schemas import Message


class PollingClient:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.polling = asyncio.Event()

    def with_credentials(self, credentials):
        self.credentials = credentials

    async def get_updates(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return self.response
        self.polling.set()
        await asyncio.Event().wait()


class WeixinLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._use_workspace(Path(temporary.name))

    def _use_workspace(self, root):
        self.root = root
        self.store = WeixinStateStore(self.root)
        self.credentials = WeixinCredentials("saved-token", "https://example.test", "bot", "owner")
        self.store.save_credentials(self.credentials)
        self.store.save_sync_buf("bot", "saved-cursor")
        self.store.save_context_tokens("bot", {"owner": "saved-context"})

    def adapter(self, client):
        return WeixinAdapter(
            SimpleNamespace(workspace_dir=self.root),
            WeixinAdapterConfig(account_id="bot"), runtime_dir=self.root, client=client,
        )

    @staticmethod
    def message(key):
        return {"message_type": 1, "message_id": key, "from_user_id": "owner", "context_token": "ctx",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}]}

    async def _poll_agent(self, model, page, *, pause=None, send_error=None):
        storage = MessageStorage(str(self.root / "messages.db"))
        agent = fixtures.AgentInboxTests()._build_agent(storage, model)
        agent.workspace = self.root
        await agent.turn_store.recover()
        client = PollingClient({"msgs": page, "get_updates_buf": "new"})
        client.send_text_message = AsyncMock(return_value={}, side_effect=send_error)
        adapter = self.adapter(client)
        adapter.config.send_retries = 0
        adapter.agent = agent
        adapter.config.send_typing = False
        entered = asyncio.Event()
        if pause in {"before_history", "after_history"}:
            store = agent.message_handler.store_user_message

            async def interrupted(*args, **kwargs):
                if pause == "after_history":
                    await store(*args, **kwargs)
                entered.set()
                await asyncio.Event().wait()

            agent.message_handler.store_user_message = interrupted
        work = asyncio.create_task(adapter.run())
        try:
            async with asyncio.timeout(3):
                await client.polling.wait()
                if pause:
                    await (model.started if pause == "model" else entered).wait()
                else:
                    while adapter._processing_tasks:
                        await asyncio.sleep(0.005)
        finally:
            await adapter.stop()
            await asyncio.wait_for(work, 3)
        return agent, client.send_text_message.await_count

    async def _check_resume(self, pause):
        model = fixtures._HoldTextModel()
        model.release.set()
        source = self.message("recover")
        first, sent = await self._poll_agent(model, [source], pause=pause)
        self.assertEqual(sent, 0)
        self.assertEqual(await first.message_storage.get_message_count(), int(pause == "after_history"))
        self.assertEqual(list(self.store.checkpoint("bot")[1].values()), [source])
        self.assertFalse(model.calls)
        resumed, sent = await self._poll_agent(model, [])
        self.assertEqual(sent, 1)
        messages = await resumed.message_storage.get_messages()
        self.assertEqual([m.content for m in messages], ["hello", "ok"])
        self.assertEqual(messages[0].metadata["turn_id"], messages[1].metadata["turn_id"])
        self.assertEqual((await resumed.turn_store.get_status())["needs_review"], 0)
        self.assertFalse(self.store.checkpoint("bot")[1])
        reopened, sent = await self._poll_agent(model, [source])
        self.assertEqual(sent, 0)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(await reopened.message_storage.get_message_count(), 2)

    async def test_missing_weixin_ack_survives_restart_without_resend(self):
        model = fixtures._HoldTextModel()
        model.release.set()
        source = self.message("lost-ack")
        _, attempts = await self._poll_agent(model, [source], send_error=httpx.ReadTimeout("lost ack"))
        self.assertEqual(attempts, 1)
        for page in ([], [source]):
            _, sent = await self._poll_agent(model, page)
            self.assertEqual(sent, 0)
            self.assertEqual(len(model.calls), 1)
            self.assertEqual(list(self.store.checkpoint("bot")[1].values()), [source])
            self.assertFalse(self.store._read_sync("bot")["recent"])

    async def test_stop_before_history_resumes_once(self):
        await self._check_resume("before_history")

    async def test_stop_after_history_before_execution_does_not_duplicate_input(self):
        await self._check_resume("after_history")

    async def test_resume_after_other_chats_uses_original_input_and_history_boundary(self):
        root = self.root
        for count in (17, 18, 25):
            with self.subTest(other_turns=count):
                self._use_workspace(root / str(count))
                model = fixtures._HoldTextModel()
                model.release.set()
                marker = f"ORIGINAL_INBOUND_BODY_{count}"
                source = self.message(f"recover-{count}")
                source["item_list"][0]["text_item"]["text"] = marker
                storage = MessageStorage(str(self.root / "messages.db"))
                api_model = fixtures._HoldTextModel()
                api_model.release.set()
                api = fixtures.AgentInboxTests()._build_agent(storage, api_model)
                api.workspace = self.root
                await api.message_handler.store_user_message(f"PRIOR_{count}", "owner", channel="weixin")
                _, sent = await self._poll_agent(model, [source], pause="after_history")
                self.assertEqual(sent, 0)
                self.assertFalse(model.calls)
                for i in range(count):
                    events = [event async for event in api.chat_events(
                        f"OTHER_TRAFFIC_{count}_{i}", user_id="another", channel="api",
                        event_id=f"api-{count}-{i}",
                    )]
                    self.assertEqual(events[-1].get("output"), "reply")
                self.assertEqual(len(api_model.calls), count)

                resumed, sent = await self._poll_agent(model, [])
                self.assertEqual(len(model.calls), 1)
                prompt = repr((model.calls, model.instructions_calls))
                self.assertEqual(prompt.count(marker), 1)
                self.assertIn(f"PRIOR_{count}", prompt)
                self.assertNotIn(f"OTHER_TRAFFIC_{count}_", prompt)
                self.assertEqual(sent, 1)
                self.assertFalse(self.store.checkpoint("bot")[1])
                self.assertEqual((await resumed.turn_store.get_status())["needs_review"], 0)
                rows = await storage.get_messages()
                self.assertEqual(sum(row.content == marker for row in rows), 1)
                _, sent = await self._poll_agent(model, [source])
                self.assertEqual(sent, 0)
                self.assertEqual(len(model.calls), 1)

    async def test_oversized_resumed_input_cannot_be_dropped_to_fit_budget(self):
        model = fixtures._HoldTextModel()
        model.release.set()
        source = self.message("oversized")
        source["item_list"][0]["text_item"]["text"] = "original " * 1500
        first, _ = await self._poll_agent(model, [source], pause="after_history")
        await first.message_storage.add_messages([
            Message(content=f"other-{i}", sender_id="another", channel="api") for i in range(50)
        ])
        with patch.dict("os.environ", XAGENT_CONTEXT_LIMIT="1024"):
            await self._poll_agent(model, [])
        self.assertFalse(model.calls)
        self.assertEqual(list(self.store.checkpoint("bot")[1].values()), [source])
        self.assertFalse(self.store._read_sync("bot")["recent"])

    async def test_stop_during_model_keeps_raw_input_for_review(self):
        model = fixtures._HoldTextModel()
        source = self.message("started")
        await self._poll_agent(model, [source], pause="model")
        model.release.set()
        for page in ([], [source]):
            reopened, sent = await self._poll_agent(model, page)
            self.assertEqual(sent, 0)
            self.assertEqual(len(model.calls), 1)
            self.assertEqual(await reopened.message_storage.get_message_count(), 1)
            self.assertEqual((await reopened.turn_store.get_status())["needs_review"], 1)
            self.assertEqual(list(self.store.checkpoint("bot")[1].values()), [source])
            self.assertFalse(self.store._read_sync("bot")["recent"])

    async def test_only_positive_completion_can_remove_inbound_payload(self):
        client = PollingClient({})
        client.send_text_message = AsyncMock(return_value={})
        adapter = self.adapter(client)
        adapter.config.send_typing = False
        adapter._credentials = self.credentials
        cases = [
            ([{"type": "duplicate", "state": "running"}, {"type": "done"}], False),
            ([{"type": "duplicate", "state": "interrupted"}, {"type": "done"}], False),
            ([{"type": "error", "error_code": "invalid_input"}, {"type": "done"}], False),
            ([{"type": "aborted"}, {"type": "done"}], False),
            ([{"type": "accepted"}], False),
            ([{"type": "done", "output": "silent"}], True),
            ([{"type": "steered"}, {"type": "done", "steered": True}], True),
        ]
        for index, (events, confirmed) in enumerate(cases):
            async def stream(**kwargs):
                for event in events:
                    yield event

            with self.subTest(events=events):
                adapter.agent = SimpleNamespace(chat_events=stream, inbox=SimpleNamespace(busy=False))
                key = f"message-{index}"
                message = self.message(key)
                self.store.stage_page("bot", "saved-cursor", "saved-cursor", {key: message})
                await adapter._process_message_safe(key, message)
                state = self.store._read_sync("bot")
                self.assertEqual(key in state["pending"], not confirmed)
                self.assertEqual(key in state["recent"], confirmed)

    async def test_page_recovers_only_unfinished_messages_after_stop(self):
        for blocked_index in range(3):
            with self.subTest(blocked_index=blocked_index):
                page = [self.message(f"{blocked_index}-{i}") for i in range(3)]
                blocked = page[blocked_index]["message_id"]
                client = PollingClient({"msgs": [*page, page[blocked_index]], "get_updates_buf": "new"})
                adapter = self.adapter(client)
                started = asyncio.Event()
                calls = []

                async def consume(message):
                    calls.append(message["message_id"])
                    if message["message_id"] == blocked:
                        started.set()
                        await asyncio.Event().wait()
                    return _InboundResult.CONFIRMED

                adapter._process_message = consume
                work = asyncio.create_task(adapter.run())
                try:
                    await asyncio.wait_for(client.polling.wait(), 2)
                    await asyncio.wait_for(started.wait(), 2)
                    async with asyncio.timeout(2):
                        while len(adapter._processing_tasks) > 1:
                            await asyncio.sleep(0.005)
                finally:
                    await adapter.stop()
                    await work
                self.assertCountEqual(calls, [m["message_id"] for m in page])
                self.assertEqual(self.store.load_sync_buf("bot"), "new")
                self.assertEqual(self.store.checkpoint("other")[1], {})
                resumed = self.adapter(PollingClient({"msgs": page, "get_updates_buf": "next"}))
                resumed._process_message = AsyncMock(return_value=_InboundResult.CONFIRMED)
                work = asyncio.create_task(resumed.run())
                try:
                    await asyncio.wait_for(resumed.client.polling.wait(), 2)
                    async with asyncio.timeout(2):
                        while resumed._processing_tasks:
                            await asyncio.sleep(0.005)
                finally:
                    await resumed.stop()
                    await work
                resumed._process_message.assert_awaited_once_with(page[blocked_index])
                self.assertEqual(self.store.checkpoint("bot")[1], {})

    async def test_legacy_checkpoint_and_large_page_are_durable_before_backpressure(self):
        self.store.sync_path("bot").write_text('{"get_updates_buf":"legacy"}')
        page = [self.message(str(i)) for i in range(24)]
        client = PollingClient({"msgs": page, "get_updates_buf": "durable"})
        adapter = self.adapter(client)
        saturated = asyncio.Event()
        started = []

        async def consume(message):
            started.append(message)
            if len(started) == 8:
                saturated.set()
            await asyncio.Event().wait()

        adapter._process_message = consume
        work = asyncio.create_task(adapter.run())
        try:
            await asyncio.wait_for(saturated.wait(), 2)
            self.assertEqual(len(adapter._processing_tasks), 8)
            self.assertEqual(client.calls[0]["sync_buf"], "legacy")
        finally:
            await adapter.stop()
            await work
        cursor, pending = self.store.checkpoint("bot")
        self.assertEqual(cursor, "durable")
        self.assertEqual(list(pending.values()), page)

    async def test_failed_page_commit_does_not_advance_poll_or_dispatch(self):
        client = PollingClient({"msgs": [self.message("a")], "get_updates_buf": "unsaved"})
        adapter = self.adapter(client)
        adapter._process_message = AsyncMock()
        adapter._poll_backoff = AsyncMock()
        with patch("xagent.integrations.weixin.state.atomic_write_bytes", side_effect=OSError("full")):
            work = asyncio.create_task(adapter.run())
            try:
                await asyncio.wait_for(client.polling.wait(), 2)
            finally:
                await adapter.stop()
                await work
        self.assertEqual(client.calls[-1]["sync_buf"], "saved-cursor")
        self.assertEqual(self.store.load_sync_buf("bot"), "saved-cursor")
        adapter._process_message.assert_not_awaited()

    async def test_failed_media_and_idless_messages_remain_recoverable(self):
        media = dict(self.message("image"), item_list=[{"type": 2, "image_item": {"media": "ref"}}])
        client = PollingClient({"msgs": [media, self.message(None), dict(media, from_user_id="stranger")]})
        adapter = self.adapter(client)
        adapter._process_message = AsyncMock(side_effect=OSError("media unavailable"))
        work = asyncio.create_task(adapter.run())
        try:
            await asyncio.wait_for(client.polling.wait(), 2)
            async with asyncio.timeout(2):
                while adapter._processing_tasks:
                    await asyncio.sleep(0.005)
        finally:
            await adapter.stop()
            await work
        saved = list(self.store.checkpoint("bot")[1].values())
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0], media)
        self.assertTrue(saved[1]["client_id"])
        self.assertEqual(adapter._process_message.await_args_list[1].args[0], saved[1])

    async def test_new_adapter_reuses_credentials_cursor_and_context_tokens(self):
        for cursor in ("saved-cursor", "next-cursor"):
            client = PollingClient({"ret": 0, "msgs": [], "get_updates_buf": "next-cursor"})
            adapter = self.adapter(client)
            states = []
            adapter.runtime_status = states.append
            running = asyncio.create_task(adapter.run())
            try:
                await asyncio.wait_for(client.polling.wait(), timeout=1)
                self.assertEqual(client.credentials.token, "saved-token")
                self.assertEqual(client.calls[0]["sync_buf"], cursor)
                self.assertEqual(adapter._context_tokens, {"owner": "saved-context"})
                self.assertEqual(states, ["connected"])
            finally:
                await adapter.stop()
                await asyncio.wait_for(running, timeout=1)
        self.assertIsNotNone(self.store.load_credentials("bot"))
        self.assertEqual(self.store.load_sync_buf("bot"), "next-cursor")

    async def test_network_break_reuses_cursor_without_traceback(self):
        class Interrupted(PollingClient):
            async def get_updates(self, **kwargs):
                if not self.calls:
                    self.calls.append(kwargs)
                    raise httpx.RemoteProtocolError("private endpoint")
                if len(self.calls) == 1:
                    self.calls.append(kwargs)
                    return {"ret": 0, "msgs": [], "get_updates_buf": "recovered"}
                return await super().get_updates(**kwargs)

        client = Interrupted(None)
        adapter = self.adapter(client)
        states = []
        adapter.runtime_status = states.append
        with self.assertLogs(adapter.logger, level="WARNING") as logged:
            running = asyncio.create_task(adapter.run())
            try:
                await asyncio.wait_for(client.polling.wait(), timeout=4)
            finally:
                await adapter.stop()
                await running
        self.assertEqual(states, ["reconnecting", "connected"])
        self.assertEqual([c["sync_buf"] for c in client.calls], ["saved-cursor", "saved-cursor", "recovered"])
        self.assertIsNone(logged.records[0].exc_info)
        self.assertNotIn("private endpoint", str(logged.output))

    async def test_expired_session_fails_and_requires_setup_without_connected_state(self):
        client = PollingClient({"ret": -14, "errmsg": "expired"})
        adapter = self.adapter(client)
        states = []
        adapter.runtime_status = states.append
        with self.assertRaisesRegex(RuntimeError, "session expired"):
            await adapter.run()
        self.assertEqual(states, [])
        self.assertIsNone(self.store.load_credentials("bot"))
        self.assertEqual(self.store.load_sync_buf("bot"), "")
        self.assertEqual(self.store.load_context_tokens("bot"), {})

    async def test_missing_credentials_fail_before_polling(self):
        self.store.delete_credentials("bot")
        client = PollingClient({"ret": 0})
        adapter = self.adapter(client)
        with self.assertRaisesRegex(RuntimeError, "credentials are missing"):
            await adapter.run()
        self.assertEqual(client.calls, [])
