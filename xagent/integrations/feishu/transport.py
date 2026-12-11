"""Run the SDK's process-global WebSocket loop separately from the Agent loop."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from threading import Lock

from .binding import GroupSettings


async def inbound_message(channel, modes, message, groups):
    if message.sender_is_bot or not message.sender_id or not message.message_id or not message.chat_id:
        return None
    group = message.chat_type in {"group", "topic"}
    if not (message.chat_type == "p2p" or (group and (message.mentioned_bot or groups.generation(message.chat_id)))):
        return None
    if message.content.kind not in {"text", "post"}:
        return None
    notice = None
    command = message.body_text.strip()
    if group and message.mentioned_bot and command in {"开启自然参与", "关闭自然参与"}:
        from lark_channel.api.im.v1.model.get_chat_request import GetChatRequest
        request = GetChatRequest.builder().chat_id(message.chat_id).user_id_type("open_id").build()
        try:
            info = await channel.client.im.v1.chat.aget(request)
            if info.success() and info.data and info.data.owner_id == message.sender.open_id and message.sender.open_id:
                enabled = command == "开启自然参与"
                groups.set_enabled(message.chat_id, enabled)
                notice = ("本群已开启自然参与。接收未 @ 的消息需要开通并发布 im:message.group_msg 权限。"
                          if enabled else "本群已关闭自然参与。")
            else:
                notice = "请由本群群主修改自然参与设置。"
        except Exception:
            notice = "未能更新本群设置，请检查群信息权限后重试。"
    thread = message.conversation.thread_id
    topic = bool(thread or message.chat_type == "topic")
    if group and not topic:
        mode = modes.get(message.chat_id)
        if not mode:
            # An ordinary group can display messages as topics. A topic root
            # may have no thread_id until someone replies to it.
            from lark_channel.api.im.v1.model.get_chat_request import GetChatRequest
            request = GetChatRequest.builder().chat_id(message.chat_id).build()
            try:
                info = await channel.client.im.v1.chat.aget(request)
                if info.success() and info.data:
                    mode = "topic" if info.data.group_message_type == "thread" else info.data.chat_mode
                    if mode:
                        modes.set(message.chat_id, mode)
            except Exception:
                pass  # Unknown mode: keep the reply anchored to the source.
        topic = mode != "group"
    topic_id = (thread or message.raw.get("root_id") or message.message_id) if topic else ""
    return {
        "text": message.body_text.strip() or message.content_text.strip(),
        "user_id": message.sender_id, "sender_name": message.sender_name or "",
        "chat_id": message.chat_id, "message_id": message.message_id,
        "thread_id": topic_id,
        "parent_id": message.raw.get("parent_id", ""),
        "mentioned_bot": message.mentioned_bot,
        "has_mentions": bool(message.mentions),
        "time_ms": message.create_time,
        "group": group,
        "notice": notice,
    }


async def serve(channel, emit, reader, groups):
    from lark_channel import ChatModeCacheConfig
    from lark_channel.channel.chat_mode import ChatModeCache

    modes = ChatModeCache(ChatModeCacheConfig(ttl_seconds=60))
    async def on_message(message):
        data = await inbound_message(channel, modes, message, groups)
        if data and data["text"]:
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
                result = await channel.send(req["chat_id"], {"text": req["text"]}, req["options"])
                emit({"kind": "receipt", "id": req["id"], "ok": result.success,
                      "sent_ids": result.chunk_ids or ([result.message_id] if result.message_id else []),
                      "retryable": getattr(result.error, "retryable", False),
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
        groups = GroupSettings(Path(credentials.pop("runtime_dir")), credentials["app_id"])
        channel = FeishuChannel(**credentials, transport="ws", log_level=LogLevel.WARNING,
                                policy=PolicyConfig(require_mention=False),
                                safety=SafetyConfig(text_batch=TextBatchConfig(max_messages=1, delay_ms=0)))
        await serve(channel, emit, reader, groups)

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
