"""Weixin iLink DM <-> xAgent bridge."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import re
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import httpx

from ...core.agent import Agent
from ...core.config import AgentConfig
from ...core.outbound import remove_text_spans, resolve_outbound_workspace_path, workspace_markdown_links
from ...core.runtime.tasks import run_scheduled_turn
from ...core.runtime.task_receipts import (
    DeliveryRejectedError, DeliveryUncertainError, is_strict_task_delivery, journal_delivery, strict_task_delivery,
)
from ...core.runtime import (
    ScheduledDeliveryContext,
    current_delivery_context,
    SubconsciousDelivery,
    persist_subconscious_delivery,
    resolve_contacts_path,
    scheduled_delivery_context,
    upsert_contact,
)
from ...schemas.attachment import (
    ATTACHMENT_KIND_IMAGE,
    attachment_kind,
    attachment_markdown,
    save_workspace_attachment_bytes,
    workspace_attachment_from_path,
)
from ...utils.file_lock import finish_write
from ...utils.image_utils import (
    DEFAULT_IMAGE_TRANSPORT_MAX_BYTES,
    DEFAULT_IMAGE_TRANSPORT_MAX_EDGE,
    compress_image_bytes_for_transport,
    workspace_blob_url,
)
from .client import SESSION_EXPIRED_ERRCODE, WeixinApiError, WeixinClient, _error_code, raise_for_api_error
from .config import WeixinAdapterConfig
from .media import ITEM_FILE, ITEM_IMAGE, ITEM_TEXT, ITEM_VIDEO, ITEM_VOICE, InboundMedia, download_inbound_media, upload_outbound_media
from .send import extract_text, make_client_id, split_text
from .state import ReplyReceipt, WeixinCredentials, WeixinStateStore


WEIXIN_INBOUND_IMAGE_DIR = "assets/inbound/weixin/images"
WEIXIN_ATTACHMENT_DIR = "assets/inbound/weixin/files"
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class _InboundResult(Enum):
    CONFIRMED = "confirmed"
    DEFERRED = "deferred"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class _WeixinOutboundAttachment:
    kind: str
    path: Path
    caption: str = ""
    blob_url: str = ""


@dataclass(frozen=True)
class _WeixinInboundPayload:
    text: str
    image_sources: list[str]
    attachments: list[dict[str, Any]]


class _TypingTicketCache:
    def __init__(self, ttl_seconds: float) -> None:
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[str, float]] = {}

    def get(self, user_id: str) -> Optional[str]:
        entry = self._cache.get(user_id)
        if not entry:
            return None
        ticket, created_at = entry
        if time.monotonic() - created_at >= self.ttl_seconds:
            self._cache.pop(user_id, None)
            return None
        return ticket

    def set(self, user_id: str, ticket: str) -> None:
        self._cache[user_id] = (ticket, time.monotonic())


def _inbound_message_id(message: dict[str, Any]) -> str:
    return str(message.get("message_id") or "").strip() or str(message.get("client_id") or "").strip()


class _MessageDeduplicator:
    def __init__(self, ttl_seconds: float = 300.0) -> None:
        self.ttl_seconds = ttl_seconds
        self._seen: dict[tuple[str, str], float] = {}

    def is_duplicate(self, key: tuple[str, str]) -> bool:
        now = time.monotonic()
        cutoff = now - self.ttl_seconds
        for existing, timestamp in list(self._seen.items()):
            if timestamp < cutoff:
                self._seen.pop(existing, None)
        if key in self._seen:
            return True
        self._seen[key] = now
        return False

    def forget(self, key: tuple[str, str]) -> None:
        self._seen.pop(key, None)


class _UserChatLock:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0


class WeixinAdapter:
    """Bridge iLink direct messages to an in-process xAgent instance."""

    channel_name = "weixin"

    def __init__(
        self,
        agent: Agent,
        config: WeixinAdapterConfig,
        *,
        runtime_dir: str | Path,
        logger: Optional[logging.Logger] = None,
        client: Optional[WeixinClient] = None,
        state_store: Optional[WeixinStateStore] = None,
    ) -> None:
        self.agent = agent
        self.config = config
        self.runtime_dir = Path(runtime_dir).expanduser().resolve()
        self.logger = logger or logging.getLogger(self.__class__.__name__)
        self.state_store = state_store or WeixinStateStore(self.runtime_dir)
        self.client = client
        self._owns_client = client is None
        self._credentials: Optional[WeixinCredentials] = None
        self._context_tokens: dict[str, str] = {}
        self._chat_locks: dict[str, _UserChatLock] = {}
        self._processing_tasks: set[asyncio.Task[None]] = set()
        self._processing_keys: set[str] = set()
        self._inbox_slots = asyncio.Semaphore(8)
        self._typing_cache = _TypingTicketCache(config.typing_ticket_ttl_seconds)
        self._dedup = _MessageDeduplicator()
        self._stop_event = asyncio.Event()
        self._contacts_file = resolve_contacts_path(self.runtime_dir)
        self._accepting = True
        self._client_closed = False
        self._poll_task: asyncio.Task | None = None
        self.runtime_activity = None

    async def run(self) -> None:
        credentials = self.state_store.load_credentials(self.config.account_id)
        if credentials is None:
            raise RuntimeError("Weixin channel credentials are missing. Run: xagent weixin setup")
        self._credentials = credentials
        self._context_tokens = self.state_store.load_context_tokens(credentials.account_id)
        if self.client is None:
            self.client = WeixinClient(
                base_url=credentials.base_url or self.config.base_url,
                token=credentials.token,
                channel_version=self.config.channel_version,
                cdn_base_url=self.config.cdn_base_url,
            )
        else:
            self.client.with_credentials(credentials)

        try:
            self._poll_task = asyncio.create_task(self._poll_loop())
            if not self._accepting:
                self._poll_task.cancel()
            try:
                await asyncio.shield(self._poll_task)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                await self._stop_event.wait()
        finally:
            if self._poll_task is not None:
                self._poll_task.cancel()
                await asyncio.gather(self._poll_task, return_exceptions=True)
            await self._cancel_processing_tasks()
            if self._owns_client and self.client is not None:
                await self.client.aclose()
            self._client_closed = True

    def quiesce(self) -> None:
        self._accepting = False
        if self._poll_task is not None:
            self._poll_task.cancel()

    @property
    def resources_closed(self) -> bool:
        return not any(not task.done() for task in self._processing_tasks) and (self.client is None or self._client_closed)

    async def stop(self) -> None:
        self.quiesce()
        self._stop_event.set()

    async def _poll_loop(self) -> None:
        assert self.client is not None and self._credentials is not None
        account = self._credentials.account_id
        sync_buf = None
        timeout_ms = self.config.poll_timeout_ms
        consecutive_failures = 0
        self.logger.info("Weixin long-poll started account=%s", _safe_id(self._credentials.account_id))

        while not self._stop_event.is_set():
            try:
                if sync_buf is None:
                    sync_buf, pending = await asyncio.to_thread(self.state_store.checkpoint, account)
                    for key, message in pending.items():
                        await self._create_processing_task(key, message)
                response = await self.client.get_updates(sync_buf=sync_buf, timeout_ms=timeout_ms)
                suggested_timeout = response.get("longpolling_timeout_ms")
                if isinstance(suggested_timeout, int) and suggested_timeout > 0:
                    timeout_ms = suggested_timeout

                ret = response.get("ret", 0)
                errcode = response.get("errcode", 0)
                code = _error_code(ret, errcode)
                if code is not None:
                    if code == SESSION_EXPIRED_ERRCODE:
                        self.logger.error("Weixin session expired. Stop the channel and rerun: xagent channel weixin setup --force")
                        await finish_write(asyncio.to_thread(self.state_store.clear_sync_buf, account))
                        self.state_store.clear_context_tokens(self._credentials.account_id)
                        self.state_store.delete_credentials(self._credentials.account_id)
                        self._context_tokens.clear()
                        self._stop_event.set()
                        raise RuntimeError("Weixin session expired. Run setup again.")
                    consecutive_failures += 1
                    self.logger.warning(
                        "Weixin getupdates failed ret=%s errcode=%s errmsg=%s (%s/%s)",
                        ret,
                        errcode,
                        response.get("errmsg", ""),
                        consecutive_failures,
                        self.config.max_consecutive_failures,
                    )
                    await self._poll_backoff(consecutive_failures)
                    if consecutive_failures >= self.config.max_consecutive_failures:
                        consecutive_failures = 0
                    continue

                new_sync_buf = str(response.get("get_updates_buf") or "")
                page = {}
                for message in response.get("msgs") or []:
                    if not isinstance(message, dict) or not self._eligible(message):
                        continue
                    if not _inbound_message_id(message):
                        # No server identity: stable for local recovery only.
                        message = dict(message, client_id="local-" + uuid.uuid4().hex)
                    identity = [account, str(message["from_user_id"]).strip(), _inbound_message_id(message)]
                    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                    page.setdefault(key, message)
                if page or (new_sync_buf and new_sync_buf != sync_buf):
                    cursor = new_sync_buf or sync_buf
                    # A failed directory sync may follow a successful rename.
                    # Re-read both fields before polling again in that case.
                    previous, sync_buf = sync_buf, None
                    ready = await finish_write(asyncio.to_thread(
                        self.state_store.stage_page, account, previous, cursor, page,
                    ))
                    sync_buf = cursor
                    for key, message in ready.items():
                        await self._create_processing_task(key, message)
                consecutive_failures = 0
                callback = getattr(self, "runtime_status", None)
                if callback:
                    callback("connected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stop_event.is_set():
                    raise
                consecutive_failures += 1
                if isinstance(exc, (httpx.TransportError, asyncio.TimeoutError)):
                    self.logger.warning(
                        "Weixin poll interrupted (%s/%s): %s. Reconnecting from saved cursor.",
                        consecutive_failures, self.config.max_consecutive_failures, type(exc).__name__,
                    )
                else:
                    self.logger.exception("Unexpected Weixin poll failure")
                await self._poll_backoff(consecutive_failures)
                if consecutive_failures >= self.config.max_consecutive_failures:
                    consecutive_failures = 0

    async def _poll_backoff(self, consecutive_failures: int) -> None:
        callback = getattr(self, "runtime_status", None)
        if callback:
            callback("reconnecting")
        delay = self.config.backoff_delay_seconds if consecutive_failures >= self.config.max_consecutive_failures else self.config.retry_delay_seconds
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def _create_processing_task(self, key: str, message: dict[str, Any]) -> None:
        if key in self._processing_keys:
            return
        # Backpressure the poller instead of creating unbounded media downloads
        # and per-sender lock waiters. The rest of the page is already durable.
        await self._inbox_slots.acquire()
        if not self._accepting:
            self._inbox_slots.release()
            return
        create = self.runtime_activity.create_task if self.runtime_activity is not None else asyncio.create_task
        try:
            task = create(self._process_message_safe(key, message))
        except BaseException:
            self._inbox_slots.release()
            raise
        self._processing_keys.add(key)
        self._processing_tasks.add(task)
        task.add_done_callback(lambda done: self._on_processing_task_done(done, key))

    def _on_processing_task_done(self, task: asyncio.Task[None], key: str) -> None:
        self._inbox_slots.release()
        self._processing_keys.discard(key)
        self._processing_tasks.discard(task)
        if not task.cancelled() and task.exception():
            self.logger.error("Unhandled Weixin message processing error", exc_info=task.exception())

    async def _cancel_processing_tasks(self) -> None:
        tasks = list(self._processing_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _process_message_safe(self, key: str, message: dict[str, Any]) -> None:
        assert self._credentials is not None
        try:
            result = await self._process_message(message)
            if result is _InboundResult.CONFIRMED:
                await finish_write(asyncio.to_thread(self.state_store.acknowledge, self._credentials.account_id, key))
            elif result is _InboundResult.NEEDS_REVIEW:
                self.logger.warning("Weixin inbound retained for review key=%s", key)
        except Exception:
            self.logger.exception("Weixin inbound processing deferred from=%s", _safe_id(message.get("from_user_id")))

    async def _process_message(self, message: dict[str, Any]) -> _InboundResult:
        if not self._should_route_message(message):
            # A local duplicate may still be executing. Never acknowledge it
            # on behalf of the original handler.
            return _InboundResult.DEFERRED
        user_id = str(message.get("from_user_id") or "").strip()
        result = _InboundResult.DEFERRED
        try:
            result = await self._route_dm(message, user_id)
            return result
        except DeliveryUncertainError:
            return _InboundResult.NEEDS_REVIEW
        finally:
            if result is not _InboundResult.CONFIRMED:
                self._dedup.forget((user_id, _inbound_message_id(message)))

    async def _route_dm(self, message: dict[str, Any], user_id: str) -> _InboundResult:
        if self._is_stop_command(message):
            return await self._handle_stop_command(message, user_id=user_id)
        if self._should_join_running_turn(user_id, message):
            return await self._handle_dm(message, user_id=user_id)
        entry = self._chat_locks.get(user_id)
        if entry is None:
            entry = _UserChatLock()
            self._chat_locks[user_id] = entry
        entry.waiters += 1
        try:
            async with entry.lock:
                return await self._handle_dm(message, user_id=user_id)
        finally:
            entry.waiters -= 1
            if entry.waiters <= 0 and self._chat_locks.get(user_id) is entry:
                self._chat_locks.pop(user_id, None)

    def _eligible(self, message: dict[str, Any]) -> bool:
        if str(message.get("message_type") or "") != "1":
            return False
        user_id = str(message.get("from_user_id") or "").strip()
        if not user_id or user_id == self.config.account_id:
            return False
        if self._credentials and user_id == self._credentials.account_id:
            return False
        if self._looks_like_group_message(message):
            return False
        if not str(message.get("context_token") or "").strip():
            self.logger.debug("Skipping Weixin message without context_token from=%s", _safe_id(user_id))
            return False
        return self._is_user_allowed(user_id)

    def _should_route_message(self, message: dict[str, Any]) -> bool:
        if not self._eligible(message):
            return False
        user_id = str(message["from_user_id"]).strip()
        message_id = _inbound_message_id(message)
        return not (message_id and self._dedup.is_duplicate((user_id, message_id)))

    def _is_user_allowed(self, user_id: str) -> bool:
        allow_users = set(self.config.allow_users)
        owner_user_id = self.config.owner_user_id or (self._credentials.user_id if self._credentials else "")
        if self.config.owner_only:
            return user_id == owner_user_id or user_id in allow_users
        if allow_users:
            return user_id in allow_users or user_id == owner_user_id
        return True

    @staticmethod
    def _looks_like_group_message(message: dict[str, Any]) -> bool:
        if message.get("group_id"):
            return True
        values = [message.get("from_user_id"), message.get("to_user_id"), message.get("session_id")]
        return any("@chatroom" in str(value or "") for value in values)

    def _should_join_running_turn(self, user_id: str, message: dict[str, Any]) -> bool:
        """True when this user's plain text can join their own running turn.

        Media and any message that does not belong to the turn already
        running stay on the per-user lock.
        """
        inbox = self.agent.inbox
        if not inbox.busy:
            return False
        if not inbox.matches_session(channel="weixin", user_id=user_id, room_name=None):
            return False
        return self._is_plain_text_message(message)

    @staticmethod
    def _is_plain_text_message(message: dict[str, Any]) -> bool:
        items = [item for item in message.get("item_list") or [] if isinstance(item, dict)]
        if not items:
            return False
        return all(int(item.get("type") or 0) == ITEM_TEXT for item in items)

    @staticmethod
    def _is_stop_command(message: dict[str, Any]) -> bool:
        """Keep the interrupt command explicit so ordinary text is unaffected."""
        if not WeixinAdapter._is_plain_text_message(message):
            return False
        text = extract_text(message.get("item_list") or []).strip().lower()
        return text in {"/stop", "/abort"}

    async def _handle_stop_command(self, message: dict[str, Any], *, user_id: str) -> _InboundResult:
        assert self._credentials is not None
        context_token = str(message.get("context_token") or "").strip()
        self._remember_context(user_id, context_token)
        source_message_id = _inbound_message_id(message)
        receipt = None
        if source_message_id:
            receipt = ReplyReceipt(
                self.state_store.root / "replies", self._credentials.account_id,
                user_id, source_message_id, self.config.text_max_chars,
            )
            if await receipt.completed():
                return _InboundResult.CONFIRMED
        ticket = self.agent.inbox.current_ticket
        stopped = bool(
            ticket is not None
            and ticket.channel == "weixin"
            and ticket.user_id == user_id
            and self.agent.abort(ticket.turn_id, channel="weixin")
        )
        text = "已请求停止当前任务。" if stopped else "当前没有可停止的任务。"
        async with receipt.locked() if receipt else nullcontext():
            await self._send_text(
                user_id=user_id,
                context_token=context_token,
                text=text,
                stable_key=f"{source_message_id or 'message'}:stop",
                receipt=receipt,
            )
            if receipt:
                await receipt.confirm("done")
        return _InboundResult.CONFIRMED

    async def _handle_dm(self, message: dict[str, Any], *, user_id: str) -> _InboundResult:
        assert self._credentials is not None
        context_token = str(message.get("context_token") or "").strip()
        self._remember_context(user_id, context_token)
        source_message_id = _inbound_message_id(message)
        receipt = None
        if source_message_id:
            receipt = ReplyReceipt(
                self.state_store.root / "replies", self._credentials.account_id,
                user_id, source_message_id, self.config.text_max_chars,
            )
            if await receipt.completed():
                return _InboundResult.CONFIRMED
        inbound = await self._build_inbound_payload(message)
        text = inbound.text.strip()
        if not text and inbound.attachments:
            text = "The user sent attachments."
        if not text:
            return _InboundResult.NEEDS_REVIEW

        try:
            upsert_contact(
                self._contacts_file,
                channel="weixin",
                user_id=user_id,
                target={
                    "user_id": user_id,
                    "account_id": self._credentials.account_id,
                },
            )
        except Exception:
            self.logger.debug("Failed to record contact for subconscious", exc_info=True)

        chat_kwargs = self._chat_kwargs(user_id=user_id, text=text, inbound=inbound)
        context = ScheduledDeliveryContext(
            channel="weixin",
            user_id=user_id,
            target={
                "user_id": user_id,
                "account_id": self._credentials.account_id,
            },
            metadata={
                "source": "weixin",
                "account_id": self._credentials.account_id,
                "message_id": source_message_id,
                "_has_reply_parts": bool(receipt and receipt.parts),
            },
        )
        typing_task: Optional[asyncio.Task[None]] = None
        try:
            if self.config.send_typing:
                typing_task = asyncio.create_task(self._typing_keepalive(user_id, context_token))
            with scheduled_delivery_context(context):
                return await self._send_event_replies(
                    user_id=user_id,
                    context_token=context_token,
                    source_message_id=source_message_id,
                    chat_kwargs=chat_kwargs,
                    receipt=receipt,
                )
        finally:
            if typing_task is not None:
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)
            if self.config.send_typing:
                await self._stop_typing(user_id, context_token)

    def _remember_context(self, user_id: str, context_token: str) -> None:
        assert self._credentials is not None
        self._context_tokens[user_id] = context_token
        self.state_store.save_context_tokens(self._credentials.account_id, self._context_tokens)

    async def _build_inbound_payload(self, message: dict[str, Any]) -> _WeixinInboundPayload:
        item_list = [item for item in message.get("item_list") or [] if isinstance(item, dict)]
        text = extract_text(item_list).strip()
        attachments: list[dict[str, Any]] = []
        image_sources: list[str] = []
        media_notes: list[str] = []
        if self.config.media_enabled:
            for item in item_list:
                inbound_media: Optional[InboundMedia] = None
                try:
                    inbound_media = await download_inbound_media(self.client, item) if self.client is not None else None
                except Exception as exc:
                    self.logger.warning("Weixin media download failed: %s", exc)
                    media_notes.append(_media_failure_note(item))
                    continue
                if inbound_media is None:
                    continue
                try:
                    attachment, image_source, markdown = self._save_inbound_media(inbound_media, _inbound_message_id(message))
                except Exception as exc:
                    self.logger.warning("Weixin media save failed: %s", exc)
                    media_notes.append(_media_failure_note(item))
                    continue
                if attachment:
                    attachments.append(attachment)
                if image_source:
                    image_sources.append(image_source)
                if markdown:
                    media_notes.append(markdown)
        if media_notes:
            text = "\n\n".join(part for part in [text, *media_notes] if part)
        return _WeixinInboundPayload(text=text, image_sources=image_sources, attachments=attachments)

    def _save_inbound_media(self, media: InboundMedia, message_id: str) -> tuple[dict[str, Any], str, str]:
        workspace_root = self._agent_workspace_root()
        if workspace_root is None:
            return {}, "", ""
        source_id = hashlib.sha1(media.resource_id.encode("utf-8")).hexdigest()[:12]
        if attachment_kind(media.mime_type, media.file_name) == ATTACHMENT_KIND_IMAGE:
            data = media.data
            compressed = compress_image_bytes_for_transport(
                data,
                mime_type=media.mime_type,
                file_name=media.file_name,
                max_bytes=DEFAULT_IMAGE_TRANSPORT_MAX_BYTES,
                max_edge=DEFAULT_IMAGE_TRANSPORT_MAX_EDGE,
            )
            output_dir = (workspace_root / WEIXIN_INBOUND_IMAGE_DIR).resolve()
            output_dir.mkdir(parents=True, exist_ok=True)
            if not output_dir.is_relative_to(workspace_root):
                return {}, "", ""
            content_hash = hashlib.sha256(compressed.data).hexdigest()[:12]
            stem = _safe_filename_part(Path(compressed.file_name).stem or media.resource_type)
            extension = _image_extension(compressed.mime_type, compressed.file_name)
            output_path = (output_dir / f"{stem}-{source_id}-{content_hash}.{extension}").resolve()
            if not output_path.is_relative_to(workspace_root):
                return {}, "", ""
            if not output_path.exists():
                output_path.write_bytes(compressed.data)
            attachment = workspace_attachment_from_path(
                output_path,
                workspace_root,
                caption="Weixin image",
                source_channel="weixin",
                source_message_id=message_id,
                source_resource_id=media.resource_id,
                source_resource_type=media.resource_type,
            )
            image_source = str(attachment.get("blob_url") or "")
            return attachment, image_source, attachment_markdown(attachment)

        attachment = save_workspace_attachment_bytes(
            media.data,
            workspace_root,
            directory=WEIXIN_ATTACHMENT_DIR,
            file_name=media.file_name,
            mime_type=media.mime_type,
            source_channel="weixin",
            source_message_id=message_id,
            source_resource_id=media.resource_id,
            source_resource_type=media.resource_type,
        )
        return attachment, "", attachment_markdown(attachment)

    def _chat_kwargs(self, *, user_id: str, text: str, inbound: _WeixinInboundPayload) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "user_message": text,
            "user_id": user_id,
            "channel": "weixin",
            "inbox_kind": "user_turn",
        }
        if inbound.image_sources and bool(getattr(self.agent, "supports_vision", True)):
            kwargs["image_source"] = (
                inbound.image_sources[0] if len(inbound.image_sources) == 1 else inbound.image_sources
            )
        if inbound.attachments:
            kwargs["attachments"] = inbound.attachments
        return kwargs

    async def _send_event_replies(
        self,
        *,
        user_id: str,
        context_token: str,
        source_message_id: str,
        chat_kwargs: Optional[dict[str, Any]] = None,
        receipt: ReplyReceipt | None = None,
    ) -> _InboundResult:
        chat_events = getattr(self.agent, "chat_events", None)
        if not callable(chat_events):
            raise RuntimeError("Agent does not support chat_events().")
        event_source = chat_events(**(chat_kwargs or {}), stream=False)
        inbox = getattr(self.agent, "inbox", None)
        timeout_seconds = AgentConfig.transport_timeout_seconds(
            run_timeout=getattr(inbox, "run_timeout", AgentConfig.DEFAULT_TURN_RUN_TIMEOUT),
            queue_timeout=getattr(inbox, "queue_timeout", AgentConfig.DEFAULT_TURN_QUEUE_TIMEOUT),
            delivery_timeout=AgentConfig.WEIXIN_DELIVERY_TIMEOUT_SECONDS,
        )
        sent_count = 0
        delivered_reply = False
        result = _InboundResult.DEFERRED
        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                async for event in event_source:
                    event_type = event.get("type")
                    if event.get("needs_review") or event_type == "aborted":
                        result = _InboundResult.NEEDS_REVIEW
                    if event_type == "error" and event.get("error_code") != "capacity":
                        # An error notice can be sent even before the input
                        # reaches history. It cannot confirm the inbound DM.
                        result = _InboundResult.NEEDS_REVIEW
                    if event_type == "duplicate":
                        # A duplicate has no delivery evidence. An interrupted
                        # parent cannot authorize dropping the original DM.
                        if event.get("state") in {"interrupted", "failed", "cancelled", "timeout"}:
                            result = _InboundResult.NEEDS_REVIEW
                        continue
                    if event_type == "steered":
                        async with receipt.locked() if receipt else nullcontext():
                            await self._send_text(
                                user_id=user_id,
                                context_token=context_token,
                                text="收到，当前任务完成后处理。",
                                stable_key=(
                                    f"{source_message_id or 'message'}:steered:"
                                    f"{event.get('event_id') or event.get('request_id') or 'ack'}"
                                ),
                                receipt=receipt,
                            )
                            delivered_reply = True
                        continue
                    if event_type == "done":
                        if result is _InboundResult.NEEDS_REVIEW:
                            return result
                        if delivered_reply and receipt:
                            async with receipt.locked():
                                await receipt.confirm("done")
                        if delivered_reply or event.get("steered") or event.get("output") == "silent":
                            return _InboundResult.CONFIRMED
                        return _InboundResult.DEFERRED
                    if event_type not in {"message_done", "error"}:
                        continue
                    sent_count += 1
                    try:
                        async with receipt.locked() if receipt else nullcontext():
                            if event_type == "message_done":
                                text = str(event.get("content") or "").strip()
                                attachments = self._outbound_attachments_from_event(event)
                                if not text and not attachments:
                                    continue
                                if event.get("phase") == "preface":
                                    await self._send_text(
                                        user_id=user_id, context_token=context_token, text=text,
                                        stable_key=f"{source_message_id or 'message'}:{sent_count}", receipt=receipt,
                                    )
                                    delivered_reply = True
                                    continue
                                await self._send_text_and_attachments(
                                    user_id=user_id, context_token=context_token,
                                    content=text, attachments=attachments,
                                    stable_key=f"{source_message_id or 'message'}:{sent_count}", receipt=receipt,
                                )
                                delivered_reply = True
                            else:
                                await self._send_text(
                                    user_id=user_id, context_token=context_token,
                                    text=str(event.get("error") or "Agent processing error."),
                                    stable_key=f"{source_message_id or 'message'}:error:{sent_count}", receipt=receipt,
                                )
                    except Exception:
                        # Finish the agent turn so a redelivery can replay its result.
                        async for _ in event_source:
                            pass
                        raise
        except asyncio.TimeoutError:
            if not deadline.expired() or sent_count:
                raise
            self.logger.error(
                "Agent call timed out after %ss for user=%s",
                timeout_seconds,
                _safe_id(user_id),
            )
            async with receipt.locked() if receipt else nullcontext():
                await self._send_text(
                    user_id=user_id, context_token=context_token,
                    text="Agent processing timed out. Please try again.",
                    stable_key=f"{source_message_id or 'message'}:timeout", receipt=receipt,
                )
        finally:
            close = getattr(event_source, "aclose", None)
            if callable(close):
                await close()
        return result

    async def _send_text_and_attachments(
        self,
        *,
        user_id: str,
        context_token: str,
        content: str,
        attachments: list[_WeixinOutboundAttachment],
        stable_key: str,
        receipt: ReplyReceipt | None = None,
    ) -> None:
        explicit_attachments = self._dedupe_outbound_attachments(attachments)
        seen_paths = {attachment.path for attachment in explicit_attachments}
        text, parsed = self._split_outbound_attachments(content, seen_paths=seen_paths)
        if text.strip():
            await self._send_text(user_id=user_id, context_token=context_token, text=text, stable_key=stable_key, receipt=receipt)
        for index, attachment in enumerate([*explicit_attachments, *parsed], start=1):
            await self._send_attachment(
                user_id=user_id, context_token=context_token, attachment=attachment,
                stable_key=f"{stable_key}:media:{index}", receipt=receipt,
            )

    async def _send_text(
        self, *, user_id: str, context_token: str, text: str, stable_key: str, receipt: ReplyReceipt | None = None,
    ) -> None:
        assert self.client is not None
        chunks = split_text(self._format_message(text), receipt.text_limit if receipt else self.config.text_max_chars)
        for index, chunk in enumerate(chunks, start=1):
            part = f"{stable_key}:text:{index}"
            if receipt and receipt.confirmed(part):
                continue
            client_id = make_client_id(stable_key=part)
            async with receipt.sending_part(part) if receipt else nullcontext():
                await journal_delivery(part, lambda: self._call_send_with_retries(
                    lambda cid=client_id, body=chunk: self.client.send_text_message(
                        to_user_id=user_id,
                        text=body,
                        context_token=context_token,
                        client_id=cid,
                        timeout_ms=self.config.api_timeout_ms,
                    ),
                    label=f"text:{index}", durable_reply=receipt is not None,
                ), description=f"Text part {index}", payload=chunk)
            if index < len(chunks) and self.config.send_chunk_delay_seconds > 0:
                await asyncio.sleep(self.config.send_chunk_delay_seconds)

    async def _send_attachment(
        self, *, user_id: str, context_token: str, attachment: _WeixinOutboundAttachment,
        stable_key: str, receipt: ReplyReceipt | None = None,
    ) -> None:
        assert self.client is not None
        if receipt and receipt.confirmed(stable_key):
            return
        if attachment.caption.strip():
            await self._send_text(user_id=user_id, context_token=context_token, text=attachment.caption.strip(), stable_key=f"{stable_key}:caption", receipt=receipt)
        try:
            async def upload():
                outbound = await upload_outbound_media(
                    self.client, to_user_id=user_id, path=attachment.path,
                    force_file_attachment=attachment.kind != "image" and attachment.path.suffix.lower() in {".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac", ".aac"},
                )
                return {"item": outbound.item, "client_id_suffix": outbound.client_id_suffix}
            uploaded = await journal_delivery(f"{stable_key}:upload", upload,
                description=f"Upload {attachment.path.name}", uncertain_on_error=False, payload=str(attachment.path))
            from .media import OutboundMedia
            outbound = OutboundMedia(**uploaded)
            client_id = make_client_id(stable_key=f"{stable_key}:{outbound.client_id_suffix}")
            async with receipt.sending_part(stable_key) if receipt else nullcontext():
                await journal_delivery(f"{stable_key}:send", lambda: self._call_send_with_retries(
                    lambda: self.client.send_message_item(
                        to_user_id=user_id,
                        item=outbound.item,
                        context_token=context_token,
                        client_id=client_id,
                        timeout_ms=self.config.api_timeout_ms,
                    ),
                    label=f"attachment:{attachment.path.name}", durable_reply=receipt is not None,
                ), description=f"Send {attachment.path.name}", payload=str(attachment.path))
        except Exception as exc:
            self.logger.warning("Weixin attachment send failed path=%s: %s", attachment.path, exc)
            if is_strict_task_delivery() or (receipt and receipt.sending):
                # Do not claim failure or send a fallback after an unknown outcome.
                raise
            await self._send_text(
                user_id=user_id,
                context_token=context_token,
                text=f"Attachment send failed, saved in workspace: {attachment.blob_url or self._path_to_workspace_blob_url(attachment.path)}",
                stable_key=f"{stable_key}:error", receipt=receipt,
            )
            if receipt:
                raise

    async def _call_send_with_retries(self, call, *, label: str, durable_reply: bool = False) -> dict[str, Any]:
        last_error: Optional[Exception] = None
        attempts = 1 if is_strict_task_delivery() else max(1, self.config.send_retries + 1)
        for attempt in range(1, attempts + 1):
            try:
                response = await call()
                raise_for_api_error(response, label)
                return response
            except Exception as exc:
                if isinstance(exc, WeixinApiError) and exc.status_code == 0 and exc.code is not None:
                    payload = exc.payload if isinstance(exc.payload, dict) else {}
                    message = (
                        f"Weixin {label} rejected: code={exc.code} "
                        f"ret={payload.get('ret')} errcode={payload.get('errcode')} errmsg={exc}"
                    )
                    if str(exc).strip().lower() == "prepare failed":
                        message += "; possible session window/quota limit; after a new inbound message, retry delivery only"
                    raise DeliveryRejectedError(message) from exc
                not_connected = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                if durable_reply and not not_connected:
                    raise
                if not_connected and (is_strict_task_delivery() or (durable_reply and attempt == attempts)):
                    raise DeliveryRejectedError(
                        f"Weixin {label} connection was not established ({type(exc).__name__})",
                        retryable=True,
                    ) from exc
                last_error = exc
                if attempt >= attempts:
                    break
                await asyncio.sleep(self.config.send_retry_delay_seconds * attempt)
        assert last_error is not None
        raise last_error

    async def _typing_keepalive(self, user_id: str, context_token: str) -> None:
        try:
            while True:
                await self._send_typing(user_id, context_token, status=1)
                await asyncio.sleep(self.config.typing_keepalive_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.debug("Weixin typing keepalive failed for %s: %s", _safe_id(user_id), exc)

    async def _stop_typing(self, user_id: str, context_token: str) -> None:
        try:
            await self._send_typing(user_id, context_token, status=2)
        except Exception as exc:
            self.logger.debug("Weixin typing stop failed for %s: %s", _safe_id(user_id), exc)

    async def _send_typing(self, user_id: str, context_token: str, *, status: int) -> None:
        if self.client is None:
            return
        ticket = self._typing_cache.get(user_id)
        if not ticket:
            config = await self.client.get_config(user_id=user_id, context_token=context_token, timeout_ms=self.config.api_timeout_ms)
            ticket = str(config.get("typing_ticket") or "")
            if not ticket:
                return
            self._typing_cache.set(user_id, ticket)
        await self.client.send_typing(user_id=user_id, typing_ticket=ticket, status=status, timeout_ms=self.config.api_timeout_ms)

    def _can_handle_scheduled_task(self, task) -> bool:
        return task.kind == "task" and task.delivery_channel == "weixin" and self.client is not None

    async def execute_scheduled_task(self, task) -> dict[str, Any]:
        if task.task_type == "message":
            content = task.content.strip()
            if not content:
                raise ValueError("scheduled Weixin task produced no content")
            return {"content": content, "attachments": []}
        if task.task_type != "agent":
            raise ValueError(f"unsupported scheduled Weixin task type: {task.task_type}")
        user_id = str(task.target.get("user_id") or task.delivery_user_id or "").strip()
        parent = current_delivery_context()
        context = ScheduledDeliveryContext(
            channel="weixin", user_id=user_id, target=task.target,
            metadata={**(parent.metadata if parent else {}), "source": "scheduled_task", "task_id": task.task_id},
        )
        result = await run_scheduled_turn(self.agent, task, context)
        if result.get("output") == "silent":
            return result
        content = result["content"]
        attachments = self._outbound_attachments_from_event(result)
        if not content and not attachments:
            raise ValueError("scheduled Weixin task produced no final result")
        return {"content": content, "attachments": [
            {**asdict(item), "path": str(item.path)} for item in attachments
        ]}

    async def deliver_scheduled_task(self, task, prepared: dict[str, Any], run_id: str) -> dict[str, Any]:
        user_id = str(task.target.get("user_id") or task.delivery_user_id or "").strip()
        if not user_id:
            raise ValueError("scheduled Weixin task is missing user_id")
        context_token = self._context_tokens.get(user_id)
        if not context_token:
            raise ValueError(f"scheduled Weixin task cannot send to {user_id}: no cached context_token")
        content = str(prepared.get("content") or "")
        attachments = self._outbound_attachments_from_event(prepared)
        if not content and not attachments:
            raise ValueError("scheduled Weixin task produced no content")
        await self._send_text_and_attachments(
            user_id=user_id,
            context_token=context_token,
            content=content,
            attachments=attachments,
            stable_key=f"scheduled:{run_id}",
        )
        return {"accepted": True, "transport": "weixin", "request_id": run_id}

    async def deliver_subconscious_message(self, delivery: SubconsciousDelivery) -> None:
        if delivery.recipient.channel != "weixin":
            raise ValueError(f"Weixin runtime cannot deliver subconscious channel {delivery.recipient.channel!r}")
        user_id = str(delivery.recipient.target.get("user_id") or delivery.recipient.user_id or "").strip()
        if not user_id:
            raise ValueError("subconscious Weixin delivery is missing user_id")
        context_token = self._context_tokens.get(user_id)
        if not context_token:
            raise ValueError(f"subconscious Weixin delivery cannot send to {user_id}: no cached context_token")
        try:
            # One send attempt: a lost response may still mean the message arrived.
            with strict_task_delivery():
                await self._send_text_and_attachments(
                    user_id=user_id,
                    context_token=context_token,
                    content=delivery.content,
                    attachments=[],
                    stable_key=f"subconscious:{delivery.created_at.isoformat(sep=' ')}:{user_id}",
                )
        except DeliveryRejectedError:
            raise
        except Exception as exc:
            raise DeliveryUncertainError("Weixin proactive send was not confirmed") from exc
        try:
            await persist_subconscious_delivery(
                self.agent,
                delivery,
                channel="weixin",
                recipient_id=user_id,
            )
        except Exception:
            self.logger.debug("Failed to persist Weixin subconscious delivery", exc_info=True)

    def _split_outbound_attachments(self, text: str, *, seen_paths: Optional[set[Path]] = None) -> tuple[str, list[_WeixinOutboundAttachment]]:
        if not isinstance(text, str) or not text:
            return "", []
        seen_paths = set(seen_paths or set())
        attachments: list[_WeixinOutboundAttachment] = []
        spans: list[tuple[int, int]] = []

        for span, path, _ in workspace_markdown_links(text, self._agent_workspace_root()):
            spans.append(span)
            if path in seen_paths:
                continue
            attachments.append(_WeixinOutboundAttachment(
                kind="image" if self._is_outbound_image(path) else "file",
                path=path,
                blob_url=self._path_to_workspace_blob_url(path),
            ))
            seen_paths.add(path)

        return remove_text_spans(text, spans), attachments

    def _outbound_attachments_from_event(self, event: dict[str, Any]) -> list[_WeixinOutboundAttachment]:
        raw = event.get("attachments")
        if not isinstance(raw, list):
            return []
        result: list[_WeixinOutboundAttachment] = []
        seen: set[Path] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            source = str(item.get("blob_url") or item.get("path") or "").strip()
            path = self._resolve_outbound_workspace_path(source)
            if path is None or path in seen:
                continue
            raw_kind = str(item.get("kind") or "").strip().lower()
            result.append(_WeixinOutboundAttachment(
                kind=raw_kind if raw_kind in {"image", "file"} else ("image" if self._is_outbound_image(path) else "file"),
                path=path,
                caption=str(item.get("caption") or "").strip(),
                blob_url=str(item.get("blob_url") or "").strip() or self._path_to_workspace_blob_url(path),
            ))
            seen.add(path)
        return result

    @staticmethod
    def _dedupe_outbound_attachments(attachments: list[_WeixinOutboundAttachment]) -> list[_WeixinOutboundAttachment]:
        deduped: list[_WeixinOutboundAttachment] = []
        seen: set[Path] = set()
        for attachment in attachments:
            path = attachment.path.expanduser().resolve()
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            deduped.append(_WeixinOutboundAttachment(attachment.kind, path, attachment.caption, attachment.blob_url))
        return deduped

    def _resolve_outbound_workspace_path(self, source: str) -> Optional[Path]:
        return resolve_outbound_workspace_path(source, self._agent_workspace_root())

    def _path_to_workspace_blob_url(self, path: Path) -> str:
        workspace_root = self._agent_workspace_root()
        if workspace_root is None:
            return ""
        resolved = path.expanduser().resolve()
        if not resolved.is_relative_to(workspace_root):
            return ""
        return workspace_blob_url(resolved.relative_to(workspace_root).as_posix())

    def _agent_workspace_root(self) -> Optional[Path]:
        workspace_dir = getattr(self.agent, "workspace_dir", None)
        if workspace_dir is None:
            return None
        return Path(workspace_dir).expanduser().resolve()

    @staticmethod
    def _is_outbound_image(path: Path) -> bool:
        mime_type, _ = mimetypes.guess_type(path.name)
        return bool(mime_type and mime_type.startswith("image/"))

    @staticmethod
    def _format_message(content: str) -> str:
        return str(content or "").strip()


def _safe_id(value: Any, keep: int = 8) -> str:
    text = str(value or "").strip()
    if len(text) <= keep:
        return text or "?"
    return text[:keep]


def _safe_filename_part(value: str) -> str:
    text = _SAFE_FILENAME_RE.sub("-", str(value or "").strip()).strip(".-_")
    return text[:48] or "weixin-media"


def _image_extension(mime_type: str, file_name: str = "") -> str:
    if mime_type == "image/jpeg":
        return "jpg"
    if mime_type.startswith("image/"):
        return mime_type.split("/", 1)[1].replace("jpeg", "jpg")
    suffix = Path(file_name).suffix.lower().lstrip(".")
    return suffix if suffix in {"png", "jpg", "jpeg", "gif", "webp", "bmp"} else "jpg"


def _media_failure_note(item: dict[str, Any]) -> str:
    item_type = int(item.get("type") or 0)
    if item_type == ITEM_IMAGE:
        return "[Received image - download failed]"
    if item_type == ITEM_VIDEO:
        return "[Received video - download failed]"
    if item_type == ITEM_FILE:
        file_name = str((item.get("file_item") or {}).get("file_name") or "file")
        return f"[Received file: {file_name} - download failed]"
    if item_type == ITEM_VOICE:
        return "[Received voice message - download failed]"
    return "[Received media - download failed]"
