"""Bridge Feishu conversations to the Agent and its persistent scheduler."""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import sys
from functools import partial
from contextlib import aclosing
from uuid import NAMESPACE_URL, uuid4, uuid5

from ...core.runtime.channel_activity import ChannelActivity
from ...core.runtime.ownership import runtime_paths
from ...core.runtime.task_receipts import DeliveryRejectedError, DeliveryUncertainError, journal_delivery
from ...core.runtime.tasks import ScheduledDeliveryContext, scheduled_delivery_context
from ...schemas import Message, RoleType
from ...utils.text_chunks import split_text
from ..group_chat import GroupChat
from .binding import GroupSettings, secret_path

logger = logging.getLogger(__name__)


class FeishuAdapter:
    def __init__(self, agent, config, runtime_dir):
        self.agent = agent
        self.app_id = config.get("app_id", "")
        self.secret_file = secret_path(runtime_dir, self.app_id)
        self.runtime_dir = runtime_dir
        self.groups = GroupSettings(runtime_dir, self.app_id)
        # The on-disk group history already uses the app ID as its namespace.
        self.group_chat = GroupChat(agent, "feishu", self.app_id, archive_namespace=self.app_id)
        self.domain = "https://open.larksuite.com" if config.get("brand") == "lark" else "https://open.feishu.cn"
        self.lock_path = runtime_paths(runtime_dir).socket_path.parent / f"feishu-{self.app_id}.lock"
        self.runtime_activity = ChannelActivity()
        self.runtime_status = lambda state: None
        self.process = None
        self._receipts = {}
        self._stopping = False

    @property
    def resources_closed(self):
        return self.process is None or self.process.returncode is not None

    def quiesce(self):
        self.runtime_activity.quiesce()

    async def run(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another local Agent is connected to this Feishu app") from exc
            credentials = {"app_id": self.app_id, "app_secret": self.secret_file.read_text().strip(), "domain": self.domain}
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "xagent.integrations.feishu.transport",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=2**22,
            )
            try:
                if self._stopping:
                    return
                await self._write({**credentials, "runtime_dir": str(self.runtime_dir)})
                while line := await self.process.stdout.readline():
                    data = json.loads(line)
                    if data["kind"] == "state":
                        self.runtime_status(data["state"])
                    elif data["kind"] == "message" and self.runtime_activity.accepting:
                        self.runtime_activity.create_task(self._handle_message(data))
                    elif data["kind"] == "receipt":
                        future = self._receipts.get(data["id"])
                        if future and not future.done():
                            future.set_result(data)
                if not self._stopping:
                    raise RuntimeError("Feishu transport exited")
            finally:
                for future in self._receipts.values():
                    if not future.done():
                        future.set_exception(DeliveryUncertainError("Feishu disconnected before acknowledgement"))
                await self._close_process()

    async def _close_process(self):
        proc = self.process
        if proc and proc.returncode is None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def stop(self):
        self.quiesce()
        self._stopping = True
        await self._close_process()

    async def _write(self, data):
        self.process.stdin.write((json.dumps(data, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def _send(self, target, text, key, *, quote_source=False):
        if target.get("app_id") != self.app_id or not target.get("chat_id"):
            raise DeliveryRejectedError("Feishu conversation belongs to a different or missing binding")
        thread = bool(target.get("room_name") and target.get("thread_id"))
        options = {"uuid": str(uuid5(NAMESPACE_URL, key)), "receive_id_type": "chat_id"}
        if quote_source or thread:
            if not target.get("message_id"):
                raise DeliveryRejectedError("Feishu reply target is missing")
            options.update(reply_to=target["message_id"], reply_in_thread=thread, reply_target_gone="fail")
        request = uuid4().hex
        receipt = asyncio.get_running_loop().create_future()
        self._receipts[request] = receipt
        try:
            await self._write({"id": request, "chat_id": target["chat_id"], "text": text, "options": options})
            result = await asyncio.wait_for(receipt, 90)
        except (OSError, asyncio.TimeoutError) as exc:
            raise DeliveryUncertainError("Feishu did not acknowledge the send") from exc
        finally:
            self._receipts.pop(request, None)
        if not result["ok"]:
            code = result.get("code")
            if isinstance(code, int) and code > 0:
                raise DeliveryRejectedError(f"Feishu rejected the message (code {code})",
                                            retryable=result.get("retryable", False))
            raise DeliveryUncertainError("Feishu did not confirm delivery")
        ids = result.get("sent_ids") or []
        if target.get("room_name"):
            message = self._outgoing(target, text, ids)
            self.group_chat.sent(message, self.groups.generation(target["chat_id"]))
        return ids

    @staticmethod
    def _outgoing(target, text, ids):
        return Message(content=text, role=RoleType.ASSISTANT, sender_id="agent", channel="feishu",
                       recipient_id=target["room_name"], room_name=target["room_name"],
                       metadata={"source_message_id": target["message_id"], "sent_ids": ids})

    async def _send_and_record(self, target, key, text, *, quote_source=False):
        ids = await self._send(target, text, key, quote_source=quote_source)
        await self.group_chat.record(self._outgoing(target, text, ids), ids[0] if ids else key)

    async def _handle_message(self, data):
        target = {"app_id": self.app_id, **{key: data[key] for key in ("user_id", "message_id", "chat_id", "thread_id")}}
        chat = data["chat_id"]
        room = "/".join(filter(None, [chat, data["thread_id"]])) if data["group"] else None
        target["room_name"] = room
        try:
            generation = self.groups.generation(chat) if room else 0
            if not generation and not data.get("notice"):
                if not room or data["mentioned_bot"]:
                    await self._agent_reply(data, target)
                return
            message = Message(content=data["text"], role=RoleType.USER, channel="feishu",
                              sender_id=data["user_id"], recipient_id=chat, room_name=room,
                              metadata={"sender_name": data["sender_name"], "message_id": data["message_id"],
                                        "parent_id": data.get("parent_id"), "addressed": data["mentioned_bot"],
                                        "addressed_elsewhere": bool(data.get("has_mentions") and not data["mentioned_bot"])})
            if data.get("time_ms"):
                message.timestamp = data["time_ms"] / 1000
            key = f"{self.app_id}:{data['message_id']}"
            if data.get("notice"):
                await self.group_chat.record(message, data["message_id"])
                await self._send_and_record(target, f"feishu:{key}:notice", data["notice"], quote_source=True)
                return
            await self.group_chat.handle(
                message, parent_room=chat, generation=generation,
                enabled=lambda: self.runtime_activity.accepting and self.groups.generation(chat) == generation,
                direct_reply=partial(self._agent_reply, data, target),
                ambient_reply=partial(self._send_and_record, target, key + ":1"),
            )
        except Exception:
            logger.exception("Failed to handle Feishu message %s", data["message_id"])

    async def _agent_reply(self, data, target, instructions="", quote=None):
        room = target["room_name"]
        ctx = ScheduledDeliveryContext(channel="feishu", user_id=data["user_id"], target=target)
        with scheduled_delivery_context(ctx):
            events = self.agent.chat_events(
                user_message=data["text"], user_id=ctx.user_id, sender_name=data["sender_name"],
                channel="feishu", room_name=room, inbox_kind="user_turn", stream=False,
                extra_message_metadata={"room_scoped": True} if instructions else None,
                channel_instructions=instructions,
                event_id=f"feishu:{self.app_id}:{data['message_id']}",
            )
            async with aclosing(events):
                part = 0
                async for event in events:
                    if event.get("type") == "message_done":
                        text = event.get("content")
                    elif event.get("type") == "error":
                        text = "Agent processing failed. Please try again."
                    else:
                        continue
                    if text:
                        part += 1
                        await self._send(target, text, f"{self.app_id}:{data['message_id']}:{part}",
                                         quote_source=bool(room) if quote is None else quote())

    def _can_handle_scheduled_task(self, task):
        return task.kind == "task" and task.delivery_channel == "feishu"

    async def execute_scheduled_task(self, task):
        if task.task_type != "message" or not task.content.strip():
            raise ValueError("Expected a Feishu reminder with text")
        return {"content": task.content.strip(), "attachments": []}

    async def deliver_scheduled_task(self, task, prepared, run_id):
        if prepared.get("attachments") or not prepared.get("content"):
            raise DeliveryRejectedError("Feishu reminders currently support text")
        # Keep each acknowledged part durable so a failed later part can be retried.
        for index, part in enumerate(split_text(prepared["content"])):
            key = f"feishu:scheduled:{run_id}:{index}"
            await journal_delivery(
                str(index), lambda part=part, key=key: self._send(task.target, part, key),
                description="Feishu reminder", payload=part,
            )
        return {"accepted": True, "transport": "feishu", "request_id": run_id}
