import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import socket
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from PIL import Image

from xagent.core.runtime.task_receipts import DeliveryRejectedError
from xagent.core.runtime.tasks import AsyncTaskScheduler, current_delivery_context, enqueue_scheduled_task, get_scheduled_task
from xagent.integrations.feishu.adapter import FeishuAdapter
from xagent.integrations.feishu.binding import save_binding
from xagent.components.message import MessageStorage
from xagent.core.tooling.manager import ToolManager
from xagent.core.config import ReplyType
from xagent.core.handlers.message import MessageHandler
from xagent.schemas import Message
from xagent.interfaces.cli.channels import channel_readiness
from xagent.interfaces.cli.parser import build_parser


class FeishuBindingTests(unittest.TestCase):
    def test_terminal_binding_uses_agent_root_and_stores_only_app_id_in_config(self):
        from xagent.interfaces.cli.setup import handle_init_feishu
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("channels: {}\n")

            async def register(*, app_preset, on_qr_code, addons, source):
                self.assertEqual(app_preset["name"], "jun")
                self.assertIn("im:message.group_msg", addons["scopes"]["tenant"])
                self.assertIn("im:chat.members:read", addons["scopes"]["tenant"])
                self.assertIn("im:message:readonly", addons["scopes"]["tenant"])
                self.assertIn("im:resource", addons["scopes"]["tenant"])
                on_qr_code({"url": "https://example.test/auth", "expire_in": 60})
                return {"client_id": "cli_test", "client_secret": "private-value"}

            args = build_parser().parse_args(["feishu", "setup", "--agent", "jun"])
            with patch("xagent.interfaces.cli.setup._runtime_dir", return_value=root), patch.dict(
                "sys.modules", {"lark_oapi": SimpleNamespace(aregister_app=register)}
            ), patch("qrcode.QRCode.print_ascii") as qr:
                self.assertEqual(handle_init_feishu(args), 0)
                qr.assert_called_once()
            self.assertNotIn("private-value", (root / "config.yaml").read_text())
            self.assertEqual((root / "feishu/accounts/cli_test").stat().st_mode & 0o777, 0o600)
            self.assertTrue(channel_readiness({"channels": {"feishu": {"app_id": "cli_test"}}}, "feishu", root)[0])


class FeishuTransportTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the installed SDK, its WS worker and the durable reminder target."""

    async def test_missing_roster_permission_keeps_group_messages_and_avoids_repeated_lookups(self):
        from xagent.integrations.feishu.transport import GroupInfoCache, inbound_message

        channel = Mock()
        channel.get_chat_members = AsyncMock(side_effect=PermissionError())
        groups = GroupInfoCache(channel)
        groups.get = AsyncMock(return_value=("Garden", "group"))
        message = SimpleNamespace(sender_is_bot=False, sender_id="ou_user", sender_name=None,
                                  message_id="om_first", chat_id="oc_one", chat_type="group",
                                  content=SimpleNamespace(kind="text"), conversation=SimpleNamespace(thread_id=""),
                                  raw={}, body_text="hello", mentioned_bot=False, mentions=[], create_time=1)
        for _ in range(2):
            inbound = await inbound_message(groups, message)
            self.assertEqual((inbound["text"], inbound["user_id"], inbound["sender_name"]), ("hello", "ou_user", ""))
        message.chat_id = "oc_another"
        message.sender_name = "Jia"
        self.assertEqual((await inbound_message(groups, message))["sender_name"], "Jia")
        message.chat_type, message.sender_name = "p2p", None
        self.assertEqual((await inbound_message(groups, message))["sender_name"], "")
        channel.get_chat_members.assert_awaited_once()

    async def test_group_info_cache_reuses_names_and_handles_an_unreadable_group(self):
        from xagent.integrations.feishu.transport import GroupInfoCache

        info = SimpleNamespace(name="Garden", group_message_type="thread", chat_mode="group")
        lookup = AsyncMock(side_effect=[SimpleNamespace(success=lambda: True, data=info), TimeoutError()])
        channel = Mock()
        channel.client.im.v1.chat.aget = lookup
        groups = GroupInfoCache(channel)
        self.assertEqual(await groups.get("oc_first"), ("Garden", "topic"))
        self.assertEqual(await groups.get("oc_first"), ("Garden", "topic"))
        self.assertEqual(await groups.get("oc_other"), ("", None))
        self.assertEqual(lookup.await_count, 2)

    async def test_mentions_replies_and_reminders_stay_in_the_original_conversation(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        server_socket = socket.socket()
        server_socket.bind(("127.0.0.1", 0))
        port = server_socket.getsockname()[1]
        app = FastAPI()
        outgoing = asyncio.Queue()
        frames = asyncio.Queue()
        recalled = set()
        buffer = BytesIO()
        Image.new("RGB", (2, 2)).save(buffer, format="PNG")
        png = buffer.getvalue()
        pdf = b"%PDF-1.7\nfixture file"
        downloads, uploads = [], []

        @app.websocket("/events")
        async def events(ws: WebSocket):
            await ws.accept()
            try:
                while frame := await frames.get():
                    await ws.send_bytes(frame)
                    await ws.receive_bytes()
            except WebSocketDisconnect:
                pass

        @app.api_route("/{endpoint:path}", methods=["POST", "GET"])
        async def api(endpoint: str, request: Request):
            if endpoint == "callback/ws/endpoint":
                return {"code": 0, "data": {"URL": f"ws://127.0.0.1:{port}/events?device_id=d&service_id=1"}}
            if "tenant_access_token" in endpoint:
                return {"code": 0, "tenant_access_token": "tenant", "expire": 3600}
            if endpoint.endswith("bot/v3/info"):
                return {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "Bot"}}
            if endpoint.endswith("/members"):
                self.assertEqual(request.query_params["member_id_type"], "open_id")
                return {"code": 0, "data": {"has_more": False, "items": [
                    {"member_id": "ou_person", "name": "小林"}, {"member_id": "ou_member", "name": "小周"}]}}
            if "/chats/" in endpoint:
                return {"code": 0, "data": {"chat_mode": "group", "name": "示例群",
                        "group_message_type": "thread" if endpoint.endswith("/oc_topics") else "chat"}}
            if "/resources/" in endpoint:
                resource = endpoint.rsplit("/", 1)[-1]
                downloads.append((endpoint.split("/")[-3], resource, request.query_params["type"]))
                if resource == "img_v2_fixture":
                    return Response(png, media_type="image/png")
                if resource == "file_v2_fixture":
                    return Response(pdf, media_type="application/pdf")
                if resource in {"file_v2_audio", "file_v2_video"}:
                    return Response(resource.encode(), media_type="application/octet-stream")
                return JSONResponse({"code": 234003, "msg": "Resource unavailable"}, status_code=400)
            if endpoint in {"open-apis/im/v1/images", "open-apis/im/v1/files"}:
                async with request.form() as form:
                    if endpoint.endswith("/images"):
                        uploads.append(("image", form["image_type"], await form["image"].read()))
                        return {"code": 0, "data": {"image_key": "img_v2_uploaded"}}
                    uploads.append((form["file_type"], form["file_name"], await form["file"].read()))
                    return {"code": 0, "data": {"file_key": "file_v2_uploaded"}}
            if "/messages" in endpoint:
                await outgoing.put((endpoint, await request.json()))
                if endpoint in recalled:
                    return {"code": 230005, "msg": "Reply target unavailable"}
                return {"code": 0, "data": {"message_id": "om_out"}}
            return {"code": 1}

        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", timeout_graceful_shutdown=1))
        serving = asyncio.create_task(server.serve(sockets=[server_socket]))

        captured = []
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "chart.png").write_bytes(png)
        (workspace / "report.pdf").write_bytes(pdf)
        class Agent:
            message_storage = MessageStorage(str(root / "history.sqlite3"))
            tool_manager = ToolManager()
            workspace_dir = workspace
            async def chat_events(self, **kwargs):
                ctx = current_delivery_context()
                captured.append((kwargs, enqueue_scheduled_task(
                    task_type="message", content="reminder", run_at=datetime.now(timezone.utc) + timedelta(seconds=10),
                    tasks_dir=root / "tasks", channel=ctx.channel, user_id=ctx.user_id, target=ctx.target,
                )))
                if kwargs["attachments"]:
                    received = kwargs["attachments"][0]
                    if received["source_resource_type"] in {"audio", "video"}:
                        names = [received["path"]]
                    else:
                        names = ["chart.png", "report.pdf"] if kwargs["room_name"] else ["chart.png"]
                    yield {"type": "message_done", "content": "", "attachments": [{"path": n} for n in names]}
                else:
                    yield {"type": "message_done", "content": "reply"}

        config = save_binding(root, {"app_id": "cli_fixture", "app_secret": "fixture"})
        adapter = FeishuAdapter(Agent(), config, root)
        adapter.domain = f"http://127.0.0.1:{port}"
        adapter.lock_path = root / "connection.lock"
        ready = asyncio.Event()
        adapter.runtime_status = lambda state: ready.set() if state == "connected" else None
        transport = asyncio.create_task(adapter.run())

        def emit(msg_id, chat, *, group=False, mention=False, thread="", text=None, sender="ou_person", parent="",
                 message_type="text", content=None):
            from lark_channel.ws.pb.pbbp2_pb2 import Frame
            millis = str(int(time.time() * 1000))
            message = {"message_id": msg_id, "chat_id": chat, "chat_type": "group" if group else "p2p",
                       "message_type": message_type,
                       "content": json.dumps(content if content is not None else {
                           "text": ("@_user_1 " if mention else "") + (text or "hello")}),
                       "create_time": millis, "thread_id": thread, "parent_id": parent}
            if mention:
                message["mentions"] = [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Bot"}]
            payload = {"schema": "2.0", "header": {"event_id": msg_id, "event_type": "im.message.receive_v1",
                       "create_time": millis, "tenant_key": "tenant", "app_id": "cli_fixture"},
                       "event": {"sender": {"sender_id": {"open_id": sender}, "sender_type": "user"}, "message": message}}
            frame = Frame(SeqID=1, LogID=1, service=1, method=1, payload=json.dumps(payload).encode())
            for key, value in {"message_id": msg_id, "trace_id": msg_id, "sum": "1", "seq": "0", "type": "event"}.items():
                frame.headers.add(key=key, value=value)
            frames.put_nowait(frame.SerializeToString())

        try:
            await asyncio.wait_for(ready.wait(), 20)
            adapter.agent.model_client = SimpleNamespace(call=AsyncMock(
                return_value=(ReplyType.SIMPLE_REPLY, '{"reply":"在呢","search_query":null}')))
            adapter.agent.system_prompt = "小栖"
            emit("om_first", "oc_group", group=True, text="有人在不", sender="ou_member")
            endpoint, body = await asyncio.wait_for(outgoing.get(), 12)
            self.assertTrue(endpoint.endswith("/messages"))
            self.assertEqual(body["receive_id"], "oc_group")
            self.assertEqual(json.loads(body["content"])["text"], "在呢")
            ambient_context = adapter.agent.model_client.call.await_args.kwargs["messages"][0]["content"]
            self.assertEqual(json.loads(ambient_context)[-1]["text"], "[示例群] 有人在不")
            self.assertEqual(json.loads(ambient_context)[-1]["name"], "小周")
            emit("om_topic", "oc_group", group=True, mention=True, thread="omt_topic")
            endpoint, body = await asyncio.wait_for(outgoing.get(), 12)
            self.assertTrue(endpoint.endswith("/om_topic/reply"))
            self.assertIs(body["reply_in_thread"], True)
            self.assertIn("示例群", captured[-1][0]["channel_instructions"])
            self.assertEqual(captured[-1][0]["sender_name"], "小林")
            self.assertEqual(captured[-1][0]["extra_message_metadata"]["room_display_name"], "示例群")
            for msg_id, thread in [("om_dm", ""), ("om_dm_thread", "omt_private")]:
                emit(msg_id, "oc_private", thread=thread, sender="ou_member" if not thread else "ou_other")
                endpoint, body = await asyncio.wait_for(outgoing.get(), 12)
                self.assertTrue(endpoint.endswith("/messages"))
                self.assertEqual(body["receive_id"], "oc_private")
                self.assertNotIn("reply_in_thread", body)
                turn = captured[-1][0]
                dm = Message(channel=turn["channel"], sender_id=turn["user_id"], content=turn["user_message"],
                             metadata=turn["extra_message_metadata"])
                history = await MessageHandler(adapter.agent.message_storage).get_recent_messages(12, current_message=dm)
                self.assertEqual([m.content for m in history], [] if thread else ["有人在不", "在呢"])
                if history:
                    self.assertEqual([m.experience_content() for m in history], ["[示例群] 有人在不", "[示例群] 在呢"])
            emit("om_group", "oc_group", group=True, mention=True)
            endpoint, body = await asyncio.wait_for(outgoing.get(), 12)
            self.assertTrue(endpoint.endswith("/messages"))
            self.assertEqual(body["receive_id"], "oc_group")
            self.assertFalse(body.get("reply_in_thread"))
            emit("om_root", "oc_topics", group=True, mention=True)
            endpoint, body = await asyncio.wait_for(outgoing.get(), 12)
            self.assertTrue(endpoint.endswith("/om_root/reply"))
            self.assertTrue(body["reply_in_thread"])
            self.assertEqual([kw["room_name"] for kw, _ in captured],
                             ["oc_group/omt_topic", None, None, "oc_group", "oc_topics/om_root"])
            group_rows = await adapter.agent.message_storage.get_messages()
            self.assertEqual([(m.role.value, m.metadata["room_display_name"]) for m in group_rows],
                             [("user", "示例群"), ("assistant", "示例群")])
            self.assertEqual(group_rows[0].metadata["sender_name"], "小周")
            self.assertEqual(group_rows[0].sender_id, "ou_member")
            scheduler = AsyncTaskScheduler(
                root / "tasks", can_handle=adapter._can_handle_scheduled_task,
                execute=adapter.execute_scheduled_task, deliver=adapter.deliver_scheduled_task,
                now_provider=lambda: datetime.now(timezone.utc) + timedelta(seconds=15),
                poll_interval_seconds=0.05,
            )
            await scheduler.start()
            try:
                destinations = []
                for _ in captured:
                    endpoint, body = await asyncio.wait_for(outgoing.get(), 5)
                    self.assertEqual(json.loads(body["content"])["text"], "reminder")
                    if endpoint.endswith("/reply"):
                        self.assertTrue(body["reply_in_thread"])
                        destinations.append(endpoint.split("/")[-2])
                    else:
                        self.assertTrue(endpoint.endswith("/messages"))
                        destinations.append(body["receive_id"])
                self.assertCountEqual(destinations, ["om_topic", "oc_group", "oc_private", "oc_private", "om_root"])
            finally:
                await scheduler.stop()
            for _, task in captured:
                self.assertEqual(get_scheduled_task(root / "tasks", task.task_id).status, "completed")
            recalled.add("open-apis/im/v1/messages/om_topic/reply")
            topic_task = captured[0][1]
            with self.assertRaises(DeliveryRejectedError):
                await adapter.deliver_scheduled_task(topic_task, {"content": "new reminder"}, "recalled")
            endpoint, _ = await outgoing.get()
            self.assertIn(endpoint, recalled)
            self.assertTrue(outgoing.empty())
            emit("om_hello", "oc_group", group=True, mention=True, text="hey")
            endpoint, _ = await asyncio.wait_for(outgoing.get(), 5)
            self.assertTrue(endpoint.endswith("/messages"))
            emit("om_followup", "oc_group", group=True, text="有人在不")
            endpoint, body = await asyncio.wait_for(outgoing.get(), 5)
            self.assertTrue(endpoint.endswith("/messages"))
            self.assertEqual(json.loads(body["content"])["text"], "在呢")
            model_call = adapter.agent.model_client.call.call_args.kwargs
            self.assertIsNone(model_call["tool_specs"])
            self.assertIn('"self": true', model_call["messages"][0]["content"])
            self.assertNotIn("oc_private", model_call["messages"][0]["content"])
            emit("om_reply", "oc_group", group=True, text="提醒我", parent="om_out")
            await asyncio.wait_for(outgoing.get(), 5)
            self.assertEqual(captured[-1][0]["user_message"], "提醒我")

            emit("om_photo", "oc_private", message_type="image", content={"image_key": "img_v2_fixture"})
            endpoint, body = await asyncio.wait_for(outgoing.get(), 10)
            self.assertTrue(endpoint.endswith("/messages"))
            self.assertEqual((body["receive_id"], body["msg_type"]), ("oc_private", "image"))
            self.assertEqual(json.loads(body["content"]), {"image_key": "img_v2_uploaded"})
            photo, = captured[-1][0]["attachments"]
            self.assertEqual(photo["kind"], "image")
            self.assertEqual((workspace / photo["path"]).read_bytes(), png)

            emit("om_document", "oc_topics", group=True, mention=True, thread="omt_media", message_type="post",
                 content={"zh_cn": {"content": [[{"tag": "text", "text": "请查看"},
                                                {"tag": "file", "file_key": "file_v2_fixture", "file_name": "文档.pdf"}]]}})
            for expected, uploaded in (("image", "img_v2_uploaded"), ("file", "file_v2_uploaded")):
                endpoint, body = await asyncio.wait_for(outgoing.get(), 10)
                self.assertTrue(endpoint.endswith("/om_document/reply"))
                self.assertTrue(body["reply_in_thread"])
                self.assertEqual(body["msg_type"], expected)
                self.assertEqual(json.loads(body["content"]), {f"{expected}_key": uploaded})
            turn = captured[-1][0]
            self.assertIn("请查看", turn["user_message"])
            document, = turn["attachments"]
            self.assertEqual((document["kind"], document["source_message_id"]), ("file", "om_document"))
            self.assertEqual(document["mime_type"], "application/pdf")
            self.assertEqual((workspace / document["path"]).read_bytes(), pdf)
            self.assertEqual(downloads, [("om_photo", "img_v2_fixture", "image"),
                                         ("om_document", "file_v2_fixture", "file")])
            self.assertEqual(uploads, [("image", "message", png), ("image", "message", png),
                                       ("stream", "report.pdf", pdf)])

            emit("om_missing", "oc_private", message_type="file",
                 content={"file_key": "file_v2_missing", "file_name": "missing.pdf"})
            await asyncio.wait_for(outgoing.get(), 10)
            self.assertIn("Could not download missing.pdf", captured[-1][0]["user_message"])
            self.assertFalse(captured[-1][0]["attachments"])

            for wire_type, resource_type, suffix in (("audio", "audio", "opus"), ("media", "video", "mp4")):
                message_id, resource = f"om_{resource_type}", f"file_v2_{resource_type}"
                emit(message_id, "oc_private", message_type=wire_type, content={"file_key": resource})
                _, body = await asyncio.wait_for(outgoing.get(), 10)
                self.assertEqual(body["msg_type"], wire_type)
                self.assertEqual(downloads[-1], (message_id, resource, "file"))
                upload_type, name, payload = uploads[-1]
                self.assertEqual(upload_type, suffix)
                self.assertTrue(name.endswith(f".{suffix}"))
                self.assertEqual(payload, resource.encode())
        finally:
            await adapter.stop()
            frames.put_nowait(None)
            try:
                await asyncio.wait_for(transport, 8)
            finally:
                server.should_exit = True
                await serving


class FeishuParticipationTests(unittest.IsolatedAsyncioTestCase):
    async def test_followup_after_restart_retries_invalid_decision_and_only_restores_its_room(self):
        from xagent.core.handlers.model import ModelErrorEvent
        from xagent.schemas import Message, RoleType

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = MessageStorage(str(root / "history.sqlite3"))
            calls = AsyncMock(side_effect=[
                (ReplyType.ERROR, ModelErrorEvent("invalid_structured_output", "invalid decision")),
                (ReplyType.SIMPLE_REPLY, '{"reply":"可以再查。","search_query":null}'),
            ])
            agent = SimpleNamespace(system_prompt="小栖", model_client=SimpleNamespace(call=calls),
                                    message_storage=storage, tool_manager=ToolManager())
            adapter = FeishuAdapter(agent, {"app_id": "cli_test"}, root)
            for key, room, content in [("cli_test:om_1", "oc_group", "上一条天气回复"),
                                       ("cli_test:om_2", "oc_group/omt_other", "其他话题"),
                                       ("cli_other:om_3", "oc_group", "其他应用")]:
                await storage.record_room_message(key, Message(content=content, role=RoleType.ASSISTANT,
                                                  channel="feishu", room_name=room))
            adapter._send = AsyncMock(return_value=["om_out"])
            await adapter._handle_message(dict(group=True, chat_id="oc_group", thread_id="", user_id="ou_a",
                                               message_id="om_in", text="真的查不了？", sender_name="A", mentioned_bot=False))
            transcript = json.loads(calls.call_args.kwargs["messages"][0]["content"])
            self.assertEqual([entry["text"] for entry in transcript], ["上一条天气回复", "真的查不了？"])
            self.assertTrue(transcript[0]["self"])
            self.assertEqual(calls.await_count, 2)
            self.assertEqual(adapter._send.await_args.args[1], "可以再查。")

    async def test_newer_message_supersedes_unsent_reply_without_tools_or_cross_room_context(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        transcripts = []

        async def model_call(**kwargs):
            transcript = json.loads(kwargs["messages"][0]["content"])
            transcripts.append(transcript)
            self.assertIsNone(kwargs["tool_specs"])
            if transcript[-1]["text"] == "有人在不":
                started.set()
                await finish.wait()
                return ReplyType.SIMPLE_REPLY, '{"reply":"在呢"}'
            return ReplyType.SIMPLE_REPLY, '{"reply":null}'

        with TemporaryDirectory() as tmp:
            storage = MessageStorage(str(Path(tmp) / "history.sqlite3"))
            agent = SimpleNamespace(system_prompt="小栖", model_client=SimpleNamespace(call=model_call),
                                    message_storage=storage, tool_manager=ToolManager())
            adapter = FeishuAdapter(agent, {"app_id": "cli_test"}, Path(tmp))
            adapter._send = AsyncMock()

            def message(text, room="oc_room", thread=""):
                return {"group": True, "chat_id": room, "thread_id": thread, "user_id": "ou_a",
                        "message_id": text, "text": text, "sender_name": "A", "mentioned_bot": False}

            first = asyncio.create_task(adapter._handle_message(message("有人在不")))
            await asyncio.wait_for(started.wait(), 5)
            next_message = asyncio.create_task(adapter._handle_message(message("在，怎么啦")))
            await asyncio.sleep(0)
            finish.set()
            await asyncio.gather(first, next_message)
            await adapter._handle_message(message("隔壁的内容", room="oc_other"))
            await adapter._handle_message(message("另一话题", thread="omt_separate"))
            self.assertEqual(len(transcripts), 4)
            self.assertEqual(transcripts[1][-1]["room_speaker"]["earlier_messages_in_this_room"], ["有人在不"])
            for transcript in transcripts[-2:]:
                self.assertEqual(transcript[-1]["room_speaker"], {"display_name": "A"})
            self.assertEqual([[m["text"] for m in room] for room in transcripts[-2:]], [["隔壁的内容"], ["另一话题"]])
            adapter._send.assert_not_awaited()
            self.assertEqual(len(await storage.get_messages()), 4)
            self.assertEqual(await storage.get_recent_experience(20), [])

    async def test_weather_lookup_and_confirmed_reply_appear_in_room_history(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = MessageStorage(str(root / "history.sqlite3"))
            search = AsyncMock(return_value={"answer": "杭州，小雨", "results": []})
            calls = AsyncMock(side_effect=[
                (ReplyType.SIMPLE_REPLY, '{"reply": null, "search_query": "杭州今天的天气"}'),
                (ReplyType.SIMPLE_REPLY, "杭州有小雨。"),
            ])
            agent = SimpleNamespace(system_prompt="小栖", model_client=SimpleNamespace(call=calls),
                                    message_storage=storage, tool_manager=SimpleNamespace(get_tool={"web_search": search}.get))
            adapter = FeishuAdapter(agent, {"app_id": "cli_test"}, root)
            adapter._send = AsyncMock(return_value=["om_sent"])
            data = dict(group=True, chat_id="oc_test", thread_id="omt_one", user_id="ou_a", message_id="om_in",
                        text="杭州天气如何", sender_name="A", mentioned_bot=False)
            await adapter._handle_message(data)
            search.assert_awaited_once_with(query="杭州今天的天气")
            self.assertIn("小雨", calls.call_args.kwargs["messages"][-1]["content"])
            await adapter.group_chat.record((await storage.get_messages())[0], "om_in")
            reopened = MessageStorage(str(root / "history.sqlite3"))
            self.assertEqual([(m.role.value, m.content, m.room_name) for m in await reopened.get_messages()], [
                ("user", "杭州天气如何", "oc_test/omt_one"), ("assistant", "杭州有小雨。", "oc_test/omt_one")])
            self.assertEqual(await reopened.get_recent_experience(10), [])
