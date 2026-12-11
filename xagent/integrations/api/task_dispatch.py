"""Scheduled task dispatch for the api channel."""

from __future__ import annotations

from ..channels import MESSAGING_ADAPTERS

import logging
import time
from typing import Any, Optional

from ...core.agent import Agent
from ...core.config import AgentConfig
from ...core.runtime.tasks import run_scheduled_turn, task_delivery_context
from ...schemas.attachment import ATTACHMENT_METADATA_KEY, dedupe_attachments
from ...schemas import Message, RoleType
from .chat_service import ChatService
from .constants import CHANNEL_API
from .delivery import DeliveryBus


class TaskDispatchService:
    """Execute and deliver scheduled tasks for api channel recipients."""

    def __init__(
        self,
        agent: Agent,
        *,
        chat: ChatService,
        delivery: DeliveryBus,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.agent = agent
        self.chat = chat
        self.delivery = delivery
        self.logger = logger or logging.getLogger(self.__class__.__name__)

    def can_handle(self, task) -> bool:
        if task.kind != "task":
            return False
        # ``local`` records predate channel-scoped delivery; the api channel is
        # the default home surface, so it adopts them instead of leaving them undeliverable.
        return task.delivery_channel in (CHANNEL_API, "", "local")

    async def execute(self, task, **turn_options) -> dict[str, Any]:
        if task.task_type == "message":
            content = task.content.strip()
            if not content:
                raise ValueError("scheduled task produced no content")
            return {"content": content, "attachments": []}
        if task.task_type != "agent":
            raise ValueError(f"unsupported scheduled task type: {task.task_type}")

        user_id = task.delivery_user_id or str(task.target.get("user_id") or AgentConfig.DEFAULT_USER_ID)
        context = task_delivery_context(task, task.delivery_channel, user_id)
        channel = CHANNEL_API if context.channel in ("local", "") else context.channel
        await self.chat.acquire_slot()
        try:
            deadline = time.monotonic() + self.chat.turn_timeout_seconds
            result = await run_scheduled_turn(
                self.agent, task, context, channel=channel, **turn_options,
                wrap_events=lambda events: self.chat._iterate_before_deadline(events, deadline),
            )
        finally:
            self.chat.release_slot()
        result["attachments"] = dedupe_attachments(result["attachments"])
        return result

    async def store_delivery(self, task, result: dict[str, Any], run_id: str, *, channel: str):
        user_id = task.delivery_user_id or str(task.target.get("user_id") or "")
        if not user_id:
            raise ValueError("scheduled delivery is missing user_id")
        metadata = {
            "scheduled_run_id": run_id,
            "scheduled_task": {
                "id": task.task_id,
                "name": task.name,
                "type": task.task_type,
                "run_at": task.run_at.isoformat(sep=" "),
                "delivery": task.delivery,
                "run_id": run_id,
            }
        }
        stored_message = None
        storage = getattr(self.agent, "message_storage", None)
        get_existing = getattr(storage, "get_message_by_metadata", None)
        add_once = getattr(storage, "add_message_once", None)
        if callable(get_existing) and callable(add_once):
            stored_message = await get_existing("scheduled_run_id", run_id, role=RoleType.ASSISTANT)
            if stored_message is None:
                message = Message.create(content=str(result.get("content") or ""), role=RoleType.ASSISTANT,
                                         sender_id=getattr(self.agent, "_assistant_sender_id", "agent"))
                message.room_name = task.target.get("room_name") if channel in MESSAGING_ADAPTERS else None
                if message.room_name and task.target.get("room_display_name"):
                    metadata["room_display_name"] = task.target["room_display_name"]
                message.channel = channel
                message.recipient_id = user_id
                message.metadata.update(metadata)
                if result.get("attachments"):
                    message.metadata[ATTACHMENT_METADATA_KEY] = dedupe_attachments(result["attachments"])
                stored_message = await add_once(message, idempotency_key=run_id)
        elif task.task_type == "message":
            message_handler = getattr(self.agent, "message_handler", None)
            store_model_reply = getattr(message_handler, "store_model_reply", None)
            if callable(store_model_reply):
                stored_message = await store_model_reply(
                    str(result.get("content") or ""),
                    getattr(self.agent, "_assistant_sender_id", "agent"),
                    metadata=metadata,
                    attachments=result.get("attachments") or [],
                    channel=channel,
                    recipient_id=user_id,
                )
        if stored_message is None:
            raise ValueError("scheduled delivery requires durable message storage")
        return stored_message

    async def deliver(self, task, result: dict[str, Any], run_id: str) -> dict[str, Any]:
        stored_message = await self.store_delivery(task, result, run_id, channel=CHANNEL_API)
        await self.delivery.broadcast_scheduled_message(
            task,
            str(result.get("content") or ""),
            stored_message=stored_message,
            attachments=result.get("attachments") or [],
        )
        return {"accepted": True, "transport": "durable_history",
                "message_cursor": (stored_message.metadata or {}).get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)}
