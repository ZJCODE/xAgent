"""Run the SDK's process-global WebSocket loop separately from the Agent loop."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import sys
import time
from threading import Lock

from .media import MEDIA_KINDS, download_attachments


class GroupInfoCache:
    """Cache the display name and chat mode from the same group-info request."""

    def __init__(self, channel):
        self.channel = channel
        self.entries = OrderedDict()
        self.roster_retry_after = OrderedDict()

    async def get(self, chat_id):
        cached = self.entries.get(chat_id)
        if cached and time.monotonic() < cached[0]:
            self.entries.move_to_end(chat_id)
            return cached[1]
        from lark_channel.api.im.v1.model.get_chat_request import GetChatRequest

        # Keep the last known name during an outage. Unknown modes stay anchored.
        name, mode = (cached[1][0] if cached else "", None)
        ttl = 10
        try:
            request = GetChatRequest.builder().chat_id(chat_id).build()
            response = await asyncio.wait_for(self.channel.client.im.v1.chat.aget(request), timeout=4)
            if response.success() and response.data:
                info = response.data
                name = (info.name or "").strip()
                mode = "topic" if info.group_message_type == "thread" else info.chat_mode
                ttl = 60
        except Exception:
            pass  # Missing metadata must not prevent message delivery.
        self.entries[chat_id] = (time.monotonic() + ttl, (name, mode))
        self.entries.move_to_end(chat_id)
        if len(self.entries) > 1024:
            self.entries.popitem(last=False)
        return name, mode

    async def sender_name(self, chat_id, sender_id):
        """Match this speaker by open ID in the SDK's cached group roster."""
        if self.roster_retry_after.get(chat_id, 0) > time.monotonic():
            return ""
        try:
            members = await asyncio.wait_for(self.channel.get_chat_members(chat_id, max_pages=50), timeout=4)
        except Exception:
            # Existing apps may not have the member-list scope yet.
            self.roster_retry_after[chat_id] = time.monotonic() + 60
            self.roster_retry_after.move_to_end(chat_id)
            if len(self.roster_retry_after) > 1024:
                self.roster_retry_after.popitem(last=False)
            return ""
        self.roster_retry_after.pop(chat_id, None)
        return next(((member.name or "").strip() for member in members if member.id == sender_id), "")


async def inbound_message(groups, message):
    if message.sender_is_bot or not message.sender_id or not message.message_id or not message.chat_id:
        return None
    group = message.chat_type in {"group", "topic"}
    if not group and message.chat_type != "p2p":
        return None
    kind = message.content.kind
    if kind not in {"text", "post", "media", *MEDIA_KINDS}:
        return None
    thread = message.conversation.thread_id
    name, mode = await groups.get(message.chat_id) if group else ("", None)
    sender_name = (message.sender_name or "").strip()
    if group and (not sender_name or sender_name == message.sender_id):
        sender_name = await groups.sender_name(message.chat_id, message.sender_id)
    topic = group and (thread or message.chat_type == "topic" or mode != "group")
    topic_id = (thread or message.raw.get("root_id") or message.message_id) if topic else ""
    return {
        "text": (message.body_text.strip() or message.content_text.strip()) if kind in {"text", "post"} else "",
        "user_id": message.sender_id, "sender_name": sender_name,
        "chat_id": message.chat_id, "message_id": message.message_id,
        "thread_id": topic_id,
        "parent_id": message.raw.get("parent_id", ""),
        "mentioned_bot": message.mentioned_bot,
        "has_mentions": bool(message.mentions),
        "time_ms": message.create_time,
        "group": group, "room_display_name": name,
    }


async def serve(channel, emit, reader, workspace):
    groups = GroupInfoCache(channel)

    async def on_message(message):
        data = await inbound_message(groups, message)
        if data is None:
            return
        if message.resources:
            data["text"], attachments = await download_attachments(channel, message, workspace, data["text"])
            if attachments:
                data["attachments"] = attachments
                data["text"] = data["text"] or "The user sent attachments."
        if data["text"]:
            emit({"kind": "message", **data})

    channel.on("message", on_message)
    channel.on("reconnecting", lambda: emit({"kind": "state", "state": "reconnecting"}))
    channel.on("reconnected", lambda: emit({"kind": "state", "state": "connected"}))

    async def connect():
        await channel.start_background()
        emit({"kind": "state", "state": "connected"})

    async def send_replies():
        while line := await reader.readline():
            req = json.loads(line)
            try:
                result = await channel.send(req["chat_id"], req["message"], req["options"])
                emit({"kind": "receipt", "id": req["id"], "ok": result.success,
                      "sent_ids": result.chunk_ids or ([result.message_id] if result.message_id else []),
                      "retryable": getattr(result.error, "retryable", False),
                      "error": getattr(getattr(result.error, "code", None), "value", None),
                      "code": getattr(result.error, "raw_code", None)})
            except Exception:
                emit({"kind": "receipt", "id": req["id"], "ok": False, "code": None})

    start = asyncio.create_task(connect())
    dispatch = asyncio.create_task(send_replies())
    try:
        done, _ = await asyncio.wait((start, dispatch), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if not dispatch.done():
            await dispatch
    finally:
        start.cancel()
        dispatch.cancel()
        await asyncio.gather(start, dispatch, return_exceptions=True)
        await asyncio.to_thread(channel.stop)


def main():
    # stdout is the private protocol pipe. Keep SDK logs on stderr.
    output, sys.stdout = sys.stdout, sys.stderr
    lock = Lock()

    def emit(data):
        with lock:
            print(json.dumps(data, ensure_ascii=False), file=output, flush=True)

    # The SDK captures its dedicated WebSocket event loop at import time.
    ws_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(ws_loop)
    from lark_channel import FeishuChannel, LogLevel, PolicyConfig, SafetyConfig, TextBatchConfig

    async def run():
        reader = asyncio.StreamReader(limit=2**22)
        await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        line = await reader.readline()
        if not line:
            return
        credentials = json.loads(line)
        workspace = credentials.pop("workspace")
        channel = FeishuChannel(**credentials, transport="ws", log_level=LogLevel.WARNING,
                                policy=PolicyConfig(require_mention=False),
                                safety=SafetyConfig(text_batch=TextBatchConfig(max_messages=1, delay_ms=0)))
        await serve(channel, emit, reader, workspace)

    try:
        asyncio.run(run())
    finally:
        # SDK stop ends its loop but may leave its receive and ping tasks pending.
        tasks = asyncio.all_tasks(ws_loop)
        for task in tasks:
            task.cancel()
        if tasks:
            ws_loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        ws_loop.close()


if __name__ == "__main__":
    main()
