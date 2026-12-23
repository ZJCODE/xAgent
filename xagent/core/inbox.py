"""In-process inbox for classifying and serializing agent input.

This is a delivery/wakeup seam, not a memory store. Diary remains the only
long-term memory carrier. Observations persist without waking a turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Union

from .config import AgentConfig

INBOX_KIND_METADATA_KEY = "inbox_kind"
TASK_CONTENT_METADATA_KEY = "task_content"
SCHEDULED_AGENT_PROMPT_PREFIX = (
    "This scheduled task is now due. Execute it and return the message to deliver.\n\n"
    "Task: "
)


class InboxKind(str, Enum):
    """How an inbound item should be treated by the agent loop."""

    USER_TURN = "user_turn"
    SCHEDULED_TURN = "scheduled_turn"
    OBSERVATION = "observation"
    SUBCONSCIOUS_TURN = "subconscious_turn"


def scoped_event_key(metadata: dict) -> str:
    return hashlib.sha256((metadata["event_scope"] + "\0" + metadata["event_id"]).encode()).hexdigest()


def is_scheduled_work(metadata: Optional[Dict[str, Any]] = None) -> bool:
    """True when a stored message is a due task, not a human utterance."""
    payload = metadata or {}
    kind = str(payload.get(INBOX_KIND_METADATA_KEY) or "").strip()
    if kind == InboxKind.SCHEDULED_TURN.value:
        return True
    return str(payload.get("source") or "").strip() == "scheduled_task"


def scheduled_task_display_content(
    content: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """Return the task body, without the model-instruction wrapper."""
    payload = metadata or {}
    stored = str(payload.get(TASK_CONTENT_METADATA_KEY) or "").strip()
    if stored:
        return stored
    text = str(content or "")
    if text.startswith(SCHEDULED_AGENT_PROMPT_PREFIX):
        return text[len(SCHEDULED_AGENT_PROMPT_PREFIX) :].strip()
    return text.strip()


def _scope_text(value: Optional[str]) -> str:
    """Normalize a session field so missing and blank values compare equal."""
    return str(value or "").strip()


def normalize_inbox_kind(
    value: Optional[Union[InboxKind, str]],
    *,
    default: InboxKind = InboxKind.USER_TURN,
) -> InboxKind:
    """Coerce a caller-supplied kind to ``InboxKind``."""
    if value is None:
        return default
    if isinstance(value, InboxKind):
        return value
    raw = str(value).strip()
    if not raw:
        return default
    try:
        return InboxKind(raw)
    except ValueError:
        return default


@dataclass
class InboxItem:
    """One classified inbound item awaiting persistence and/or a turn."""

    kind: InboxKind
    content: str
    user_id: str
    channel: Optional[str] = None
    room_name: Optional[str] = None
    attachments: Optional[List[Dict[str, Any]]] = None
    image_source: Optional[Union[str, List[str]]] = None
    channel_instructions: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    stream: bool = False

    def message_metadata(self) -> Dict[str, Any]:
        """Metadata persisted on the stored user message or context event."""
        payload = dict(self.metadata or {})
        payload[INBOX_KIND_METADATA_KEY] = self.kind.value
        if self.kind is InboxKind.SCHEDULED_TURN:
            payload.setdefault("source", "scheduled_task")
            payload.setdefault(
                TASK_CONTENT_METADATA_KEY,
                scheduled_task_display_content(self.content, payload),
            )
        return payload


@dataclass
class PendingSteer:
    content: str
    metadata: Dict[str, Any]
    received_at: float  # Monotonic queue time, never persisted.


class AgentInbox:
    """Per-agent turn lock so one identity never interleaves two live turns."""

    def __init__(
        self, *, max_pending: int = AgentConfig.DEFAULT_MAX_PENDING_TURNS,
        queue_timeout: float = AgentConfig.DEFAULT_TURN_QUEUE_TIMEOUT,
        run_timeout: float = AgentConfig.DEFAULT_TURN_RUN_TIMEOUT,
    ) -> None:
        self.admission_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._abort = asyncio.Event()
        self.max_pending = max_pending
        self.queue_timeout = queue_timeout
        self.run_timeout = run_timeout
        self._pending: dict[str, TurnTicket] = {}
        self._current: TurnTicket | None = None
        self._steering: list[PendingSteer] = []
        self._steering_open = False
        self.accepting = True
        self.request_version = 0
        self._background: asyncio.Task | None = None

    @asynccontextmanager
    async def background_turn(self, version: int):
        """Claim an idle turn without counting an internal wake as human input."""
        if not self.accepting or self.busy or self.pending_count or version != self.request_version:
            raise InterruptedError("Foreground has priority")
        # Acquiring an idle lock is synchronous. Never join the foreground queue.
        await self._turn_lock.acquire()
        ticket = TurnTicket(uuid.uuid4().hex, kind=InboxKind.SUBCONSCIOUS_TURN)
        self._current = ticket
        self._background = asyncio.current_task()
        try:
            yield ticket
        finally:
            self._background = None
            self.release_turn(ticket)

    @property
    def busy(self) -> bool:
        return self._turn_lock.locked()

    def abort_requested(self) -> bool:
        return self._abort.is_set()

    def request_abort(self, turn_id: str | None = None, *, channel: str | None = None) -> bool:
        """Ask the in-flight turn to stop at the next iteration boundary.

        Returns True when a turn is busy and the request was recorded.
        Idle calls are a no-op.
        """
        current = self._current
        if current is not None and (turn_id is None or current.turn_id == turn_id) and (channel is None or current.channel == channel):
            self._abort.set()
            return True
        if turn_id is not None:
            ticket = self._pending.get(turn_id)
            if ticket is not None and (channel is None or ticket.channel == channel):
                ticket.cancelled.set()
                return True
        return False

    @property
    def current_turn_id(self) -> str | None:
        return self._current.turn_id if self._current else None

    @property
    def current_ticket(self) -> "TurnTicket | None":
        return self._current

    def matches_session(
        self,
        *,
        channel: str | None,
        user_id: str | None,
        room_name: str | None,
    ) -> bool:
        """True when a live turn belongs to this channel, user, and room."""
        current = self._current
        if current is None or current.kind is not InboxKind.USER_TURN:
            return False
        return (
            _scope_text(channel) == _scope_text(current.channel)
            and _scope_text(user_id) == _scope_text(current.user_id)
            and _scope_text(room_name) == _scope_text(current.room_name)
        )

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def reserve_turn(
        self,
        *,
        turn_id: str | None = None,
        channel: str | None = None,
        user_id: str | None = None,
        room_name: str | None = None,
        kind: InboxKind = InboxKind.USER_TURN,
        account_id: str | None = None,
    ) -> "TurnTicket":
        if not self.accepting:
            raise InboxCapacityError("Agent runtime is stopping")
        if len(self._pending) >= self.max_pending:
            raise InboxCapacityError("Agent pending queue is full")
        ticket = TurnTicket(
            kind=kind, account_id=account_id,
            turn_id=turn_id or uuid.uuid4().hex,
            channel=channel,
            user_id=user_id,
            room_name=room_name,
        )
        if ticket.turn_id in self._pending or ticket.turn_id == self.current_turn_id:
            ticket.turn_id = uuid.uuid4().hex
        self.request_version += 1
        self._pending[ticket.turn_id] = ticket
        if self._background is not None and not self._background.cancelling():
            self._abort.set()
            self._background.cancel()
        return ticket

    def discard(self, ticket: "TurnTicket") -> None:
        self._pending.pop(ticket.turn_id, None)

    def stop_accepting(self) -> None:
        self.accepting = False

    def cancel_pending(self, *, channel: str | None = None) -> None:
        for ticket in self._pending.values():
            if channel is None or ticket.channel == channel:
                ticket.cancelled.set()

    def can_steer(self, turn_id, *, channel, user_id, room_name) -> bool:
        return self._steering_open and turn_id == self.current_turn_id and self.matches_session(
            channel=channel, user_id=user_id, room_name=room_name,
        )

    def withdraw_steer(self, metadata: dict) -> None:
        self._steering = [item for item in self._steering if item.metadata is not metadata]

    def request_steer(
        self,
        turn_id: str,
        content: str,
        *,
        channel: str | None = None,
        user_id: str | None = None,
        room_name: str | None = None,
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        """Queue a steer only when it belongs to the running turn's session.

        Turn id, channel, user, and room must all match. A missing user or room
        does not match a turn that has one, so one session cannot inject into
        another. Returns True only after the text is queued. Once the turn
        stops accepting, this returns False and the caller uses the normal queue.
        """
        text = str(content or "").strip()
        if not text or not self.can_steer(turn_id, channel=channel, user_id=user_id, room_name=room_name):
            return False
        if channel == "weixin" and self._current.account_id != (metadata or {}).get("account_id"):
            return False
        self.request_version += 1
        self._steering.append(PendingSteer(text, metadata or {}, received_at=time.monotonic()))
        return True

    def close_steering(self) -> bool:
        """Reject new steers and report whether accepted text still needs draining."""
        self._steering_open = False
        return self.has_pending_steer()

    async def finish_steering(self) -> bool:
        """Close admission and wait for any provisional follow-up to commit or roll back."""
        if not self.close_steering():
            return False
        async with self.admission_lock:
            return self.has_pending_steer()

    def has_pending_steer(self) -> bool:
        return bool(self._steering)

    def take_steering(self) -> list[PendingSteer]:
        items, self._steering = self._steering, []
        return items

    def requeue_steering(self, items: list[PendingSteer]) -> None:
        """Put unconsumed steers back at the front, ahead of anything newer."""
        self._steering = [*items, *self._steering]

    async def acquire_turn(self, ticket: "TurnTicket | None" = None) -> None:
        ticket = ticket or self.reserve_turn()
        acquire = asyncio.create_task(self._turn_lock.acquire())
        cancelled = asyncio.create_task(ticket.cancelled.wait())
        try:
            try:
                remaining = max(0.0, self.queue_timeout - (time.monotonic() - ticket.created_at))
                done, _ = await asyncio.wait(
                    {acquire, cancelled}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                acquire.cancel()
                cancelled.cancel()
                await asyncio.gather(acquire, cancelled, return_exceptions=True)
            if ticket.cancelled.is_set():
                raise InboxCancelledError("Queued turn was cancelled")
            if acquire not in done or not acquire.result():
                raise InboxQueueTimeout("Agent turn queue timed out")
        except BaseException:
            # A cancellation during helper cleanup still belongs to the waiter.
            # Only this particular acquire task can prove ownership of the lock.
            if acquire.done() and not acquire.cancelled() and acquire.result():
                self._turn_lock.release()
            raise
        finally:
            self.discard(ticket)
        # No suspension between publishing the owner and returning to the caller.
        self._current = ticket
        self._steering.clear()
        self._steering_open = ticket.kind is InboxKind.USER_TURN
        self._abort.clear()

    def release_turn(self, ticket: "TurnTicket | None" = None) -> None:
        """Release the turn lock. Accepted steers must already have been drained."""
        if self._current is None or (ticket is not None and self._current is not ticket):
            return
        self._steering.clear()
        self._steering_open = False
        self._abort.clear()
        self._current = None
        if self._turn_lock.locked():
            self._turn_lock.release()


class InboxCapacityError(RuntimeError):
    pass


class InboxQueueTimeout(TimeoutError):
    pass


class InboxCancelledError(RuntimeError):
    pass


@dataclass
class TurnTicket:
    turn_id: str
    channel: str | None = None
    user_id: str | None = None
    room_name: str | None = None
    created_at: float = field(default_factory=time.monotonic)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    kind: InboxKind = InboxKind.USER_TURN
    account_id: str | None = None
    resumed: bool = False
