"""Periodic loop for autonomous proactive outreach backed by a self-visible ledger."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX platforms
    msvcrt = None

from ..config import AgentConfig
from ..inbox import is_scheduled_work
from ..providers import maintenance_reasoning_config
from .task_receipts import DeliveryRejectedError, DeliveryUncertainError, sync_task_directory as _fsync_directory

logger = logging.getLogger(__name__)


class SubconsciousOutputError(ValueError):
    """The model did not return a valid single-exit subconscious decision."""


CONTACTS_FILENAME = "contacts.json"
LEDGER_FILENAME = ".subconscious_ledger.json"
SUBCONSCIOUS_DELIVERY_RETRIES = 2
SUBCONSCIOUS_DELIVERY_RETRY_DELAY_SECONDS = 0.5
LEDGER_MAX_CYCLES = 200
LEDGER_MAX_SPOKEN = 10
LEDGER_MAX_HELD = 10
LEDGER_PROMPT_ITEMS = 6
_VALID_ACTIONS = frozenset({"speak", "hold", "quiet"})
_VALID_DECISION_KEYS = frozenset({"action", "recipient", "text", "source_id"})


@dataclass(frozen=True)
class ContactEntry:
    """A single contact entry in the persistent contacts registry."""

    channel: str
    user_id: str
    target: Dict[str, Any]
    last_seen: str  # ISO-format timestamp
    interaction_count: int = 0


@dataclass(frozen=True)
class SubconsciousDelivery:
    """A direct outbound message chosen by the subconscious loop."""

    content: str
    recipient: ContactEntry
    created_at: datetime


def load_contacts(contacts_file: Path) -> List[ContactEntry]:
    """Load contacts from the persistent JSON registry."""
    if not contacts_file.is_file():
        return []
    try:
        raw = json.loads(contacts_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    entries = raw.get("contacts")
    if not isinstance(entries, list):
        return []
    result: List[ContactEntry] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        try:
            result.append(ContactEntry(
                channel=str(item.get("channel", "")),
                user_id=str(item.get("user_id", "")),
                target=dict(item.get("target") or {}),
                last_seen=str(item.get("last_seen", "")),
                interaction_count=int(item.get("interaction_count", 0)),
            ))
        except (TypeError, ValueError):
            continue
    return result


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Write *payload* as formatted JSON to *path* atomically with fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)
    _fsync_directory(path.parent)


def save_contacts(contacts_file: Path, contacts: List[ContactEntry]) -> None:
    """Persist contacts to the JSON registry (atomic write)."""
    max_contacts = max(1, AgentConfig.SUBCONSCIOUS_MAX_CONTACTS)
    trimmed = sorted(contacts, key=lambda c: c.last_seen, reverse=True)[:max_contacts]
    payload = {
        "contacts": [
            {
                "channel": c.channel,
                "user_id": c.user_id,
                "target": c.target,
                "last_seen": c.last_seen,
                "interaction_count": c.interaction_count,
            }
            for c in trimmed
        ]
    }
    _atomic_write_json(contacts_file, payload)


@contextmanager
def _file_process_lock(target_file: Path):
    """Cross-process exclusive lock protecting JSON read-modify-write."""
    lock_path = target_file.with_name(target_file.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_path.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        else:
            lock_handle.seek(0)
            if not lock_handle.read(1):
                lock_handle.write("\0")
                lock_handle.flush()
            lock_handle.seek(0)
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        else:
            lock_handle.seek(0)
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
        lock_handle.close()


_contacts_process_lock = _file_process_lock


def upsert_contact(
    contacts_file: Path,
    channel: str,
    user_id: str,
    target: Dict[str, Any],
) -> None:
    """Record or update a contact after a user interaction."""
    with _contacts_process_lock(contacts_file):
        contacts = load_contacts(contacts_file)
        now_iso = datetime.now().replace(microsecond=0).isoformat(sep=" ")
        incoming_target = {k: v for k, v in dict(target).items() if v is not None and v != ""}
        matched = False
        updated_contacts: List[ContactEntry] = []
        for c in contacts:
            if c.channel == channel and c.user_id == user_id:
                matched = True
                merged_target = {**c.target, **dict(target), **incoming_target}
                updated_contacts.append(ContactEntry(
                    channel=channel,
                    user_id=user_id,
                    target=merged_target,
                    last_seen=now_iso,
                    interaction_count=c.interaction_count + 1,
                ))
            else:
                updated_contacts.append(c)
        if not matched:
            updated_contacts.append(ContactEntry(
                channel=channel,
                user_id=user_id,
                target=dict(target),
                last_seen=now_iso,
                interaction_count=1,
            ))
        save_contacts(contacts_file, updated_contacts)


def resolve_contacts_path(workspace: Path) -> Path:
    """Resolve the contacts JSON file path inside the workspace."""
    return workspace / CONTACTS_FILENAME


def resolve_ledger_path(workspace: Path) -> Path:
    """Resolve the subconscious ledger JSON file path inside the workspace."""
    return workspace / LEDGER_FILENAME


def _default_ledger() -> Dict[str, Any]:
    return {
        "has_reflected": False,
        "last_seen_cursor": 0,
        "last_reflection_at": None,
        "drift_offset": 0,
        "consecutive_silent_cycles": 0,
        "cycles": [],
        "spoken": [],
        "held": [],
    }


def _non_negative_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.astimezone()


def _compact_excerpt(text: Any, limit: int = 80) -> str:
    collapsed = " ".join(str(text or "").split()).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 1)].rstrip() + "…"


def load_ledger(ledger_file: Path) -> Dict[str, Any]:
    """Load the bounded subconscious ledger from disk, falling back cleanly."""
    base = _default_ledger()
    if not ledger_file.is_file():
        return base
    try:
        raw = json.loads(ledger_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(raw, dict):
        return base
    base["has_reflected"] = bool(raw.get("has_reflected", False))
    base["last_seen_cursor"] = _non_negative_int(raw.get("last_seen_cursor"), 0)
    last_ref = raw.get("last_reflection_at")
    base["last_reflection_at"] = str(last_ref).strip() if isinstance(last_ref, str) and last_ref.strip() else None
    base["drift_offset"] = _non_negative_int(raw.get("drift_offset"), 0)
    base["consecutive_silent_cycles"] = _non_negative_int(raw.get("consecutive_silent_cycles"), 0)
    if isinstance(raw.get("cycles"), list):
        base["cycles"] = [item for item in raw["cycles"] if isinstance(item, dict)][-LEDGER_MAX_CYCLES:]
    if isinstance(raw.get("spoken"), list):
        base["spoken"] = [item for item in raw["spoken"] if isinstance(item, dict)][-LEDGER_MAX_SPOKEN:]
    if isinstance(raw.get("held"), list):
        base["held"] = [item for item in raw["held"] if isinstance(item, dict)][-LEDGER_MAX_HELD:]
    return base


def save_ledger(ledger_file: Path, ledger: Dict[str, Any]) -> None:
    """Persist the bounded subconscious ledger atomically."""
    payload = {
        "has_reflected": bool(ledger.get("has_reflected", False)),
        "last_seen_cursor": _non_negative_int(ledger.get("last_seen_cursor"), 0),
        "last_reflection_at": ledger.get("last_reflection_at"),
        "drift_offset": _non_negative_int(ledger.get("drift_offset"), 0),
        "consecutive_silent_cycles": _non_negative_int(ledger.get("consecutive_silent_cycles"), 0),
        "cycles": list(ledger.get("cycles") or [])[-LEDGER_MAX_CYCLES:],
        "spoken": list(ledger.get("spoken") or [])[-LEDGER_MAX_SPOKEN:],
        "held": list(ledger.get("held") or [])[-LEDGER_MAX_HELD:],
    }
    _atomic_write_json(ledger_file, payload)


async def persist_subconscious_delivery(
    agent: Any,
    delivery: SubconsciousDelivery,
    *,
    channel: str,
    recipient_id: str,
    content: Optional[str] = None,
) -> Any:
    """Persist a delivered subconscious message into the agent's message storage."""
    message_handler = getattr(agent, "message_handler", None)
    store_model_reply = getattr(message_handler, "store_model_reply", None)
    if not callable(store_model_reply):
        return None
    return await store_model_reply(
        delivery.content if content is None else content,
        getattr(agent, "_assistant_sender_id", "agent"),
        metadata={
            "subconscious": {
                "source": "subconscious",
                "created_at": delivery.created_at.isoformat(sep=" "),
                "recipient": {
                    "channel": delivery.recipient.channel,
                    "user_id": delivery.recipient.user_id,
                    "target": delivery.recipient.target,
                },
            }
        },
        channel=channel,
        recipient_id=recipient_id,
    )


class SubconsciousLoop:
    """Periodic proactive outreach loop backed by a self-visible ledger.

    At a fixed interval, evaluate once while the foreground is idle through a
    single decision exit (`speak` | `hold` | `quiet`). Durable continuity and
    outcome feedback live in `.subconscious_ledger.json` with zero tuning knobs.
    """

    def __init__(
        self,
        agent: Any,
        *,
        workspace: Path,
        interval_seconds: Optional[float] = None,
        delivery_sink: Optional[Callable[[SubconsciousDelivery], Awaitable[None] | None]] = None,
        deliverable_channels: Optional[Iterable[str]] = None,
        contact_deliverable: Optional[Callable[[ContactEntry], bool]] = None,
        logger_: Optional[logging.Logger] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._agent = agent
        self._workspace = Path(workspace).expanduser().resolve()
        self._contacts_file = resolve_contacts_path(self._workspace)
        self._ledger_file = resolve_ledger_path(self._workspace)
        self._delivery_sink = delivery_sink
        self._deliverable_channels = self._normalize_deliverable_channels(deliverable_channels)
        self._contact_deliverable = contact_deliverable
        self._logger = logger_ or logger
        self._now_provider = now_provider
        self._enabled = AgentConfig.SUBCONSCIOUS_ENABLED
        self._interval = float(
            AgentConfig.SUBCONSCIOUS_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
        )
        self._next_think_at = time.monotonic() + self._interval
        self._thinking = False
        self._delivery_retries = SUBCONSCIOUS_DELIVERY_RETRIES
        self._delivery_retry_delay_seconds = SUBCONSCIOUS_DELIVERY_RETRY_DELAY_SECONDS
        self._source_ids: set[int] = set()

        initial_ledger = load_ledger(self._ledger_file)
        self._ledger: Dict[str, Any] = initial_ledger
        self._has_reflected: bool = bool(initial_ledger["has_reflected"])
        self._last_seen_cursor: int = int(initial_ledger["last_seen_cursor"])
        self._last_reflection_at: Optional[datetime] = _parse_iso_dt(initial_ledger["last_reflection_at"])
        self._drift_offset: int = int(initial_ledger["drift_offset"])
        self._pending_cycle_cursor: int = 0
        self._pending_reflection_at: Optional[datetime] = None
        self._pending_was_quiet: bool = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def contacts_file(self) -> Path:
        return self._contacts_file

    @property
    def ledger_file(self) -> Path:
        return self._ledger_file

    def set_deliverable_channels(self, channels: Iterable[str]) -> None:
        self._deliverable_channels = self._normalize_deliverable_channels(channels)

    def record_interaction(
        self,
        channel: str,
        user_id: str,
        target: Dict[str, Any],
    ) -> None:
        """Record a user interaction for future subconscious routing."""
        try:
            upsert_contact(
                self._contacts_file,
                channel=channel,
                user_id=user_id,
                target=target,
            )
        except Exception:
            self._logger.warning(
                "Failed to record interaction for subconscious: channel=%s user_id=%s",
                channel,
                user_id,
                exc_info=True,
            )

    def _now(self) -> datetime:
        if self._now_provider is not None:
            current = self._now_provider()
            return current if current.tzinfo is not None else current.astimezone()
        return datetime.now().astimezone()

    def _request_version(self) -> int:
        return getattr(getattr(self._agent, "inbox", None), "request_version", 0)

    async def maybe_think(self) -> None:
        """Evaluate once at a fixed interval; foreground requests always take priority."""
        if (not self._enabled or self._interval <= 0 or self._thinking
                or time.monotonic() < self._next_think_at or self._is_agent_busy()):
            return
        self._thinking = True
        self._next_think_at = time.monotonic() + self._interval
        version = self._request_version()
        generation, action_status, delivery_status = "failed", "none", "none"
        try:
            all_contacts = load_contacts(self._contacts_file)
            contacts = self._filter_deliverable_contacts(all_contacts)
            self._logger.info(
                "Subconscious recipients: total=%s weixin=%s",
                len(contacts), sum(c.channel == "weixin" for c in contacts),
            )
            decision = await self._generate_subconscious_thought(contacts)
            generation = "ok"
            if self._is_agent_busy() or self._request_version() != version:
                generation = "interrupted"
                return

            action = decision["action"]
            action_status = action
            cycle_now = self._pending_reflection_at or self._now()

            if action == "speak":
                target_key = decision["recipient"]
                recipient = next(
                    (c for c in contacts if self._contact_key(c.channel, c.user_id) == target_key),
                    None,
                )
                if recipient is None:
                    known_offline = any(
                        self._contact_key(c.channel, c.user_id) == target_key
                        for c in all_contacts
                    )
                    delivery_status = "unavailable" if known_offline else "invalid_recipient"
                elif not self._filter_deliverable_contacts([recipient]):
                    delivery_status = "unavailable"
                else:
                    try:
                        delivery_status = await self._deliver_once(
                            SubconsciousDelivery(
                                content=decision["text"],
                                recipient=recipient,
                                created_at=cycle_now,
                            ),
                            version,
                            decision.get("source_id"),
                        )
                    except InterruptedError:
                        delivery_status = "interrupted"
                        return
                    except DeliveryUncertainError:
                        delivery_status = "uncertain"
                        self._logger.warning("Subconscious delivery unconfirmed", exc_info=True)
                    except Exception:
                        delivery_status = "failed"
                        self._logger.warning("Subconscious delivery failed", exc_info=True)

                await self._record_cycle_outcome(
                    now=cycle_now,
                    action="speak",
                    decision=decision,
                    delivery_status=delivery_status,
                )
            elif action == "hold":
                await self._record_cycle_outcome(
                    now=cycle_now,
                    action="hold",
                    decision=decision,
                    delivery_status="none",
                )
            else:
                await self._record_cycle_outcome(
                    now=cycle_now,
                    action="quiet",
                    decision=decision,
                    delivery_status="none",
                )
        except SubconsciousOutputError:
            generation = "invalid_output"
            self._logger.warning("Invalid subconscious output", exc_info=True)
        except Exception:
            self._logger.warning("Subconscious generation failed", exc_info=True)
        finally:
            self._thinking = False
            self._logger.info(
                "Subconscious cycle: generation=%s action=%s delivery=%s",
                generation, action_status, delivery_status,
            )

    def _is_agent_busy(self) -> bool:
        """Return True if a foreground turn is currently running or queued."""
        inbox = getattr(self._agent, "inbox", None)
        if inbox is None:
            return False
        busy = getattr(inbox, "busy", False)
        if isinstance(busy, bool) and busy:
            return True
        pending = getattr(inbox, "pending_count", 0)
        if isinstance(pending, int) and not isinstance(pending, bool) and pending > 0:
            return True
        return False

    async def _generate_subconscious_thought(self, contacts: List[ContactEntry]) -> Dict[str, Any]:
        """Run a subconscious turn and parse the single-exit JSON decision."""
        instructions, input_messages = await self._build_subconscious_turn_context(contacts)

        model_client = getattr(self._agent, "model_client", None)
        if model_client is None:
            raise RuntimeError("Agent has no model_client")
        if not callable(getattr(model_client, "model_turn_events", None)):
            raise RuntimeError("Agent model_client does not support model_turn_events()")

        text_parts: List[str] = []
        tool_calls = []
        turn_kwargs: Dict[str, Any] = {
            "messages": input_messages,
            "tool_specs": [],
            "instructions": instructions,
            "stream": False,
            "max_tokens": AgentConfig.SUBCONSCIOUS_MAX_TOKENS,
            "reasoning": maintenance_reasoning_config(
                getattr(model_client, "reasoning", None),
                provider_name=getattr(model_client, "provider_name", None),
                model=getattr(model_client, "model", None),
            ),
        }
        from ..outbound import accepts_kwarg

        if accepts_kwarg(model_client.model_turn_events, "response_format"):
            turn_kwargs["response_format"] = self._build_response_format(contacts)
        async for model_event in model_client.model_turn_events(**turn_kwargs):
            if model_event.type in {"delta", "text"} and model_event.delta:
                text_parts.append(model_event.delta)
                continue
            if model_event.type == "tool_calls":
                tool_calls = model_event.tool_calls
                continue
            if model_event.type == "error":
                message = getattr(getattr(model_event, "error", None), "message", "")
                raise RuntimeError(f"Subconscious model error: {message or model_event.error}")

        text = "".join(text_parts).strip()
        if tool_calls:
            self._logger.warning("Subconscious returned tool calls; tools are unavailable for this turn")
            if text:
                return self._parse_subconscious_json(text)
            raise RuntimeError("Subconscious returned tool calls without text")

        if text:
            return self._parse_subconscious_json(text)

        raise RuntimeError("Subconscious model turn ended without text or tool calls")

    async def _build_subconscious_turn_context(self, contacts: List[ContactEntry]) -> tuple[list[dict], list[dict]]:
        """Build model input using conversation/memory layers plus the self-visible ledger."""
        message_handler = getattr(self._agent, "message_handler", None)
        if message_handler is None:
            raise RuntimeError("Agent has no message_handler")

        now = self._now()
        working_context = await self._collect_working_context()
        hot_window = getattr(self._agent, "recent_messages", AgentConfig.DEFAULT_RECENT_MESSAGES)
        recent_messages = await message_handler.get_recent_messages(
            limit=AgentConfig.history_fetch_depth(hot_window)
        )
        all_contacts = load_contacts(self._contacts_file)
        ledger = await self._reconcile_ledger(now=now, recent_messages=recent_messages)

        memory_context = await self._collect_memory_context()
        relationship_context = await self._collect_relationship_context(contacts, recent_messages)
        notebook_query = self._extract_notebook_recall_query(memory_context, recent_messages)
        notebook_context = await self._collect_notebook_context(notebook_query)

        sources = []
        self._source_ids.clear()
        candidate_messages = [
            msg for msg in recent_messages
            if not self._is_internal_subconscious_event(msg)
        ]
        window_messages = candidate_messages[-hot_window:]
        max_cursor = self._last_seen_cursor
        cursor_keys: list[str] = []
        new_external_count = 0
        latest_external_dt: Optional[datetime] = None

        for msg in recent_messages:
            metadata = getattr(msg, "metadata", None) or {}
            raw_cursor = metadata.get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
            if type(raw_cursor) is int and raw_cursor > max_cursor:
                max_cursor = raw_cursor
            source = metadata.get("source") or (
                "subconscious" if metadata.get("subconscious") else "unknown"
            )
            role_value = getattr(getattr(msg, "role", None), "value", None)
            is_external = (
                role_value in {"user", "environment"}
                and source != "subconscious"
                and not is_scheduled_work(metadata)
            )
            if is_external:
                msg_ts = getattr(msg, "timestamp", None)
                if isinstance(msg_ts, (int, float)):
                    msg_dt = datetime.fromtimestamp(float(msg_ts), tz=now.tzinfo)
                    if latest_external_dt is None or msg_dt > latest_external_dt:
                        latest_external_dt = msg_dt
                if not self._has_reflected:
                    if msg in window_messages:
                        new_external_count += 1
                elif type(raw_cursor) is int and raw_cursor > self._last_seen_cursor:
                    new_external_count += 1

        for c in all_contacts:
            contact_dt = _parse_iso_dt(c.last_seen)
            if contact_dt is not None and (latest_external_dt is None or contact_dt > latest_external_dt):
                latest_external_dt = contact_dt

        for msg in window_messages:
            raw_cursor = (getattr(msg, "metadata", None) or {}).get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
            if type(raw_cursor) is int:
                cursor_keys.append(str(raw_cursor))
        notified_by_source = await self._load_proactive_receipts(cursor_keys)

        for msg in window_messages:
            metadata = getattr(msg, "metadata", None) or {}
            source = metadata.get("source") or (
                "subconscious" if metadata.get("subconscious") else "unknown"
            )
            cursor = metadata.get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
            if type(cursor) is int and getattr(getattr(msg, "role", None), "value", None) in {"environment", "user"}:
                self._source_ids.add(cursor)
            is_new = (not self._has_reflected) or (type(cursor) is int and cursor > self._last_seen_cursor)
            entry: Dict[str, Any] = {
                "id": cursor,
                "excerpt": str(getattr(msg, "content", "") or "")[:120],
                "timestamp": getattr(msg, "timestamp", None),
                "sender": getattr(msg, "sender_id", None),
                "channel": getattr(msg, "channel", None),
                "source": source,
                "new": is_new,
            }
            notified = notified_by_source.get(str(cursor)) if type(cursor) is int else None
            if notified:
                entry["notified"] = notified
            sources.append(entry)

        is_quiet_period = self._has_reflected and new_external_count == 0
        if is_quiet_period:
            notebook_context, relationship_context = await self._apply_quiet_associative_drift(
                notebook_context=notebook_context,
                relationship_context=relationship_context,
            )

        self._pending_cycle_cursor = max_cursor
        self._pending_reflection_at = now
        self._pending_was_quiet = is_quiet_period

        current_time_str = now.isoformat(timespec="minutes")
        iteration_messages = message_handler.build_turn_context_messages(
            recent_messages,
            current_user_id=getattr(self._agent, "_assistant_sender_id", "agent"),
            memory_context=memory_context,
            relationship_context=relationship_context,
            notebook_context=notebook_context,
            max_messages=hot_window,
            include_images=False,
            workspace_dir=getattr(self._agent, "workspace_dir", None),
            task_mode="subconscious_json",
            current_time=current_time_str,
            working_summary=working_context.summary,
            covers_through_cursor=working_context.covers_through_cursor,
            prompt_registry=getattr(message_handler, "prompt_registry", None),
        )

        # If a test or caller overrode current_time inside build_turn_context_messages,
        # align ledger elapsed calculations with that effective clock.
        effective_now = self._extract_effective_current_time(iteration_messages, fallback=now)
        self._pending_reflection_at = effective_now

        instructions = message_handler.build_instruction_messages(
            tool_names=[],
            skills_catalog="",
            supports_vision=bool(getattr(self._agent, "supports_vision", True)),
            workspace_context="",
            is_subconscious=True,
        )

        ledger_block = self._format_ledger_context(
            ledger=ledger,
            now=effective_now,
            new_external_count=new_external_count,
            latest_external_dt=latest_external_dt,
        )
        iteration_messages.append({
            "role": "user",
            "name": "subconscious_ledger",
            "content": ledger_block,
        })

        cadence_line = self._format_reflection_cadence(
            now=effective_now,
            new_external_count=new_external_count,
        )
        iteration_messages.append({"role": "user", "content":
            f"{cadence_line}\n"
            "Sources for recent conversation records (context, not new requests; "
            "`new` marks items unseen in earlier reflections, `notified` lists recipients already sent this result, "
            "`scheduled_task` marks automation).\n" +
            json.dumps(sources, ensure_ascii=False)})

        recipients = [
            self._format_recipient_entry(c, ledger=ledger, now=effective_now)
            for c in contacts
        ]
        iteration_messages.append({"role": "user", "content":
            "Available recipients are listed below. If you speak, use the exact identifier "
            "for the person you mean; if they are absent, do not use action \"speak\".\n" +
            json.dumps(recipients, ensure_ascii=False)})
        input_messages = message_handler.sanitize_input_messages(list(iteration_messages))
        return instructions, input_messages

    @staticmethod
    def _extract_effective_current_time(messages: List[dict], *, fallback: datetime) -> datetime:
        for msg in messages:
            if msg.get("name") != AgentConfig.CURRENT_TASK_NAME:
                continue
            content = msg.get("content")
            if not isinstance(content, str) or "Current time: " not in content:
                continue
            raw_line = content.split("Current time: ", 1)[1].splitlines()[0].strip()
            parsed = _parse_iso_dt(raw_line)
            if parsed is not None:
                return parsed
        return fallback

    @staticmethod
    def _is_internal_subconscious_event(msg: Any) -> bool:
        msg_type = getattr(getattr(msg, "type", None), "value", getattr(msg, "type", None))
        if msg_type != "context_event":
            return False
        metadata = getattr(msg, "metadata", None) or {}
        return metadata.get("source") == "subconscious"

    # ------------------------------------------------------------------
    # Ledger persistence, reconciliation & rendering
    # ------------------------------------------------------------------

    async def _latest_storage_cursor(self) -> Optional[int]:
        storage = getattr(self._agent, "message_storage", None)
        getter = getattr(storage, "get_latest_message_cursor", None)
        if inspect.iscoroutinefunction(getter):
            try:
                val = await getter()
                if type(val) is int and val >= 0:
                    return val
            except Exception:
                self._logger.debug("Failed to read latest message cursor", exc_info=True)
        return None

    async def _record_cycle_outcome(
        self,
        *,
        now: datetime,
        action: str,
        decision: Dict[str, Any],
        delivery_status: str,
    ) -> None:
        now_iso = now.isoformat(timespec="seconds")
        persisted_cursor = await self._latest_storage_cursor()

        def _mutate() -> Dict[str, Any]:
            with _file_process_lock(self._ledger_file):
                ledger = load_ledger(self._ledger_file)
                cycles = list(ledger.get("cycles") or [])
                spoken = list(ledger.get("spoken") or [])
                held = list(ledger.get("held") or [])
                silent_streak = _non_negative_int(ledger.get("consecutive_silent_cycles"), 0)
                seen_cursor = max(
                    _non_negative_int(ledger.get("last_seen_cursor"), 0),
                    self._last_seen_cursor,
                )
                drift = max(
                    _non_negative_int(ledger.get("drift_offset"), 0),
                    self._drift_offset,
                )

                advance_cursor = True
                if action == "speak":
                    excerpt = _compact_excerpt(decision.get("text"), 100)
                    target_key = decision.get("recipient")
                    if delivery_status == "sent":
                        resolved_cursor = (
                            persisted_cursor
                            if type(persisted_cursor) is int and persisted_cursor > 0
                            else self._pending_cycle_cursor
                        )
                        spoken.append({
                            "ts": now_iso,
                            "recipient": target_key,
                            "excerpt": excerpt,
                            "source_id": decision.get("source_id"),
                            "cursor": resolved_cursor,
                            "delivery": "sent",
                            "echo": "pending",
                        })
                        for item in held:
                            if item.get("status") == "open" and (
                                item.get("recipient") == target_key
                                or (
                                    decision.get("source_id") is not None
                                    and item.get("source_id") == decision.get("source_id")
                                )
                            ):
                                item["status"] = "followed_up"
                                held_dt = _parse_iso_dt(item.get("ts"))
                                item["aftermath_delay_seconds"] = (
                                    max(0, int(round((now - held_dt).total_seconds())))
                                    if held_dt is not None else 0
                                )
                                item["aftermath_detail"] = excerpt
                        cycles.append({"ts": now_iso, "outcome": "spoken"})
                        silent_streak = 0
                        if type(resolved_cursor) is int and resolved_cursor > seen_cursor:
                            seen_cursor = resolved_cursor
                    elif delivery_status == "already_attempted":
                        cycles.append({"ts": now_iso, "outcome": "blocked"})
                        silent_streak += 1
                    else:
                        echo_state = "delivery_uncertain" if delivery_status == "uncertain" else "not_delivered"
                        spoken.append({
                            "ts": now_iso,
                            "recipient": target_key,
                            "excerpt": excerpt,
                            "source_id": decision.get("source_id"),
                            "cursor": None,
                            "delivery": delivery_status,
                            "echo": echo_state,
                        })
                        cycles.append({"ts": now_iso, "outcome": "blocked"})
                        silent_streak += 1
                        if delivery_status in {"unavailable", "failed"}:
                            advance_cursor = False
                elif action == "hold":
                    reason = _compact_excerpt(decision.get("text"), 160)
                    target_key = decision.get("recipient")
                    normalized_reason = " ".join(str(decision.get("text") or "").split()).casefold()
                    duplicate_open = any(
                        item.get("status") == "open"
                        and item.get("recipient") == target_key
                        and " ".join(str(item.get("reason") or "").split()).casefold() == normalized_reason
                        for item in held
                    )
                    if not duplicate_open and reason:
                        held.append({
                            "ts": now_iso,
                            "at_cursor": max(seen_cursor, self._pending_cycle_cursor),
                            "recipient": target_key,
                            "reason": reason,
                            "source_id": decision.get("source_id"),
                            "status": "open",
                        })
                    cycles.append({"ts": now_iso, "outcome": "held"})
                    silent_streak += 1
                    if self._pending_was_quiet:
                        drift += 1
                else:
                    cycles.append({"ts": now_iso, "outcome": "quiet"})
                    silent_streak += 1
                    if self._pending_was_quiet:
                        drift += 1

                if advance_cursor:
                    seen_cursor = max(seen_cursor, self._pending_cycle_cursor)
                ledger.update({
                    "has_reflected": True,
                    "last_seen_cursor": seen_cursor,
                    "last_reflection_at": now_iso,
                    "drift_offset": drift,
                    "consecutive_silent_cycles": silent_streak,
                    "cycles": cycles[-LEDGER_MAX_CYCLES:],
                    "spoken": spoken[-LEDGER_MAX_SPOKEN:],
                    "held": held[-LEDGER_MAX_HELD:],
                })
                save_ledger(self._ledger_file, ledger)
                return ledger

        updated = await asyncio.to_thread(_mutate)
        self._ledger = updated
        self._has_reflected = bool(updated["has_reflected"])
        self._last_seen_cursor = int(updated["last_seen_cursor"])
        self._last_reflection_at = _parse_iso_dt(updated["last_reflection_at"])
        self._drift_offset = int(updated["drift_offset"])

    async def _reconcile_ledger(self, *, now: datetime, recent_messages: List[Any]) -> Dict[str, Any]:
        """Deterministically reconcile spoken echoes and held aftermath against message history."""
        ledger = await asyncio.to_thread(load_ledger, self._ledger_file)
        self._ledger = ledger
        self._has_reflected = bool(ledger["has_reflected"]) or self._has_reflected
        self._last_seen_cursor = max(self._last_seen_cursor, int(ledger["last_seen_cursor"]))
        persisted_ref_at = _parse_iso_dt(ledger["last_reflection_at"])
        if persisted_ref_at is not None and (
            self._last_reflection_at is None or persisted_ref_at > self._last_reflection_at
        ):
            self._last_reflection_at = persisted_ref_at
        self._drift_offset = max(self._drift_offset, int(ledger["drift_offset"]))

        spoken = ledger.get("spoken") or []
        held = ledger.get("held") or []
        pending_cursors: List[int] = []
        needs_scan = False
        for item in spoken:
            if item.get("delivery") == "sent" and item.get("echo") == "pending":
                needs_scan = True
                if type(item.get("cursor")) is int:
                    pending_cursors.append(int(item["cursor"]))
        for item in held:
            if item.get("status") == "open":
                needs_scan = True
                if type(item.get("at_cursor")) is int:
                    pending_cursors.append(int(item["at_cursor"]))

        if not needs_scan:
            return ledger

        post_messages: List[Any] = list(recent_messages or [])
        if pending_cursors:
            storage = getattr(self._agent, "message_storage", None)
            range_reader = getattr(storage, "get_messages_in_cursor_range", None)
            if inspect.iscoroutinefunction(range_reader):
                try:
                    post_messages = await range_reader(start_exclusive=min(pending_cursors))
                except Exception:
                    self._logger.debug("Failed to scan cursor range for ledger reconciliation", exc_info=True)

        changed = False
        for idx, item in enumerate(spoken):
            if item.get("delivery") != "sent" or item.get("echo") != "pending":
                continue
            target_key = item.get("recipient")
            if not isinstance(target_key, str) or not target_key:
                continue
            start_cursor = item.get("cursor") if type(item.get("cursor")) is int else None
            sent_dt = _parse_iso_dt(item.get("ts"))
            next_sent = next(
                (
                    later for later in spoken[idx + 1:]
                    if later.get("recipient") == target_key and later.get("delivery") == "sent"
                ),
                None,
            )
            next_cursor = next_sent.get("cursor") if next_sent and type(next_sent.get("cursor")) is int else None
            next_dt = _parse_iso_dt(next_sent.get("ts")) if next_sent else None

            matched_reply = None
            for msg in post_messages:
                if not self._is_after_point(msg, cursor=start_cursor, dt=sent_dt):
                    continue
                if next_sent is not None and not self._is_before_point(msg, cursor=next_cursor, dt=next_dt):
                    break
                if self._user_message_contact_key(msg) == target_key:
                    matched_reply = msg
                    break

            if matched_reply is not None:
                msg_ts = getattr(matched_reply, "timestamp", None)
                delay = (
                    max(0, int(round(float(msg_ts) - sent_dt.timestamp())))
                    if isinstance(msg_ts, (int, float)) and sent_dt is not None
                    else 0
                )
                item["echo"] = "replied"
                item["echo_delay_seconds"] = delay
                item["echo_excerpt"] = _compact_excerpt(getattr(matched_reply, "content", ""), 80)
                changed = True
            elif next_sent is not None:
                item["echo"] = "unanswered_before_next"
                changed = True

        for item in held:
            if item.get("status") != "open":
                continue
            at_cursor = item.get("at_cursor") if type(item.get("at_cursor")) is int else None
            held_dt = _parse_iso_dt(item.get("ts"))
            target_key = item.get("recipient") if isinstance(item.get("recipient"), str) else None

            for msg in post_messages:
                if not self._is_after_point(msg, cursor=at_cursor, dt=held_dt):
                    continue
                msg_ts = getattr(msg, "timestamp", None)
                delay = (
                    max(0, int(round(float(msg_ts) - held_dt.timestamp())))
                    if isinstance(msg_ts, (int, float)) and held_dt is not None
                    else 0
                )
                if target_key:
                    if self._user_message_contact_key(msg) == target_key:
                        item["status"] = "person_spoke_first"
                        item["aftermath_delay_seconds"] = delay
                        item["aftermath_detail"] = _compact_excerpt(getattr(msg, "content", ""), 80)
                        changed = True
                        break
                    if self._assistant_message_contact_key(msg) == target_key:
                        item["status"] = "followed_up"
                        item["aftermath_delay_seconds"] = delay
                        item["aftermath_detail"] = _compact_excerpt(getattr(msg, "content", ""), 80)
                        changed = True
                        break
                else:
                    if self._user_message_contact_key(msg):
                        item["status"] = "external_activity_resumed"
                        item["aftermath_delay_seconds"] = delay
                        item["aftermath_detail"] = _compact_excerpt(getattr(msg, "content", ""), 80)
                        changed = True
                        break

            if item.get("status") == "open" and target_key and held_dt is not None:
                later_spoken = next(
                    (
                        s for s in spoken
                        if s.get("delivery") == "sent"
                        and s.get("recipient") == target_key
                        and (_parse_iso_dt(s.get("ts")) or held_dt) > held_dt
                    ),
                    None,
                )
                if later_spoken is not None:
                    spoken_dt = _parse_iso_dt(later_spoken.get("ts")) or now
                    item["status"] = "followed_up"
                    item["aftermath_delay_seconds"] = max(0, int(round((spoken_dt - held_dt).total_seconds())))
                    item["aftermath_detail"] = _compact_excerpt(later_spoken.get("excerpt", ""), 80)
                    changed = True

        if changed:
            def _save_reconciled() -> None:
                with _file_process_lock(self._ledger_file):
                    save_ledger(self._ledger_file, ledger)

            await asyncio.to_thread(_save_reconciled)

        return ledger

    @staticmethod
    def _is_after_point(msg: Any, *, cursor: Optional[int], dt: Optional[datetime]) -> bool:
        metadata = getattr(msg, "metadata", None) or {}
        msg_cursor = metadata.get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
        if type(cursor) is int and type(msg_cursor) is int:
            return msg_cursor > cursor
        msg_ts = getattr(msg, "timestamp", None)
        if dt is not None and isinstance(msg_ts, (int, float)):
            return float(msg_ts) > dt.timestamp()
        return False

    @staticmethod
    def _is_before_point(msg: Any, *, cursor: Optional[int], dt: Optional[datetime]) -> bool:
        metadata = getattr(msg, "metadata", None) or {}
        msg_cursor = metadata.get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
        if type(cursor) is int and type(msg_cursor) is int and cursor > 0:
            return msg_cursor <= cursor
        msg_ts = getattr(msg, "timestamp", None)
        if dt is not None and isinstance(msg_ts, (int, float)):
            return float(msg_ts) <= dt.timestamp()
        return True

    @classmethod
    def _user_message_contact_key(cls, msg: Any) -> str:
        role_value = getattr(getattr(msg, "role", None), "value", getattr(msg, "role", None))
        if role_value != "user":
            return ""
        metadata = getattr(msg, "metadata", None) or {}
        if is_scheduled_work(metadata):
            return ""
        channel = str(getattr(msg, "channel", None) or "").strip().lower()
        sender = str(getattr(msg, "sender_id", None) or "").strip()
        if not channel or not sender:
            return ""
        return cls._contact_key(channel, sender)

    @classmethod
    def _assistant_message_contact_key(cls, msg: Any) -> str:
        role_value = getattr(getattr(msg, "role", None), "value", getattr(msg, "role", None))
        if role_value != "assistant":
            return ""
        metadata = getattr(msg, "metadata", None) or {}
        sub = metadata.get("subconscious")
        if isinstance(sub, dict):
            rec = sub.get("recipient")
            if isinstance(rec, dict) and rec.get("channel") and rec.get("user_id"):
                return cls._contact_key(str(rec["channel"]), str(rec["user_id"]))
        channel = str(getattr(msg, "channel", None) or "").strip().lower()
        recipient_id = str(getattr(msg, "recipient_id", None) or "").strip()
        if not channel or not recipient_id:
            return ""
        return cls._contact_key(channel, recipient_id)

    def _format_ledger_context(
        self,
        *,
        ledger: Dict[str, Any],
        now: datetime,
        new_external_count: int,
        latest_external_dt: Optional[datetime],
    ) -> str:
        lines: List[str] = ["<subconscious_ledger>"]
        cadence = self._format_reflection_cadence(now=now, new_external_count=new_external_count)
        if latest_external_dt is not None:
            ext_elapsed = self._format_elapsed((now - latest_external_dt).total_seconds())
            ext_ts = latest_external_dt.strftime("%Y-%m-%d %H:%M")
            lines.append(f"{cadence} Last external interaction: {ext_elapsed} ago ({ext_ts}).")
        else:
            lines.append(cadence)

        cycles = ledger.get("cycles") or []
        recent_24h = []
        for c in cycles:
            c_dt = _parse_iso_dt(c.get("ts"))
            if c_dt is None or (now - c_dt).total_seconds() <= 86400:
                recent_24h.append(c)
        counts = {"spoken": 0, "held": 0, "quiet": 0, "blocked": 0}
        for c in recent_24h:
            outcome = str(c.get("outcome") or "")
            if outcome in counts:
                counts[outcome] += 1
        silent_streak = _non_negative_int(ledger.get("consecutive_silent_cycles"), 0)
        lines.append(
            f"Cycle ledger (last 24h: {len(recent_24h)} cycles — "
            f"spoken: {counts['spoken']}, held: {counts['held']}, quiet: {counts['quiet']}, "
            f"delivery_blocked: {counts['blocked']} · "
            f"consecutive silent cycles since last spoken: {silent_streak})."
        )

        spoken = ledger.get("spoken") or []
        if not spoken:
            lines.append("Recent proactive outreach (spoken): none recorded yet.")
        else:
            lines.append("Recent proactive outreach (spoken):")
            for item in spoken[-LEDGER_PROMPT_ITEMS:]:
                lines.append(self._format_spoken_ledger_line(item, now=now))

        held = ledger.get("held") or []
        if not held:
            lines.append("Recent held-back impulses (held): none recorded.")
        else:
            lines.append("Recent held-back impulses (held):")
            open_items = [item for item in held if item.get("status") == "open"]
            closed_items = [item for item in held if item.get("status") != "open"]
            selected_held = (open_items + closed_items[-max(0, LEDGER_PROMPT_ITEMS - len(open_items)):])[-LEDGER_PROMPT_ITEMS:]
            for item in selected_held:
                lines.append(self._format_held_ledger_line(item, now=now))

        lines.append("</subconscious_ledger>")
        return "\n".join(lines)

    @classmethod
    def _format_spoken_ledger_line(cls, item: Dict[str, Any], *, now: datetime) -> str:
        sent_dt = _parse_iso_dt(item.get("ts"))
        ts_label = sent_dt.strftime("%Y-%m-%d %H:%M") if sent_dt else "unknown"
        recipient = item.get("recipient") or "unknown"
        excerpt = item.get("excerpt") or ""
        delivery = item.get("delivery") or "sent"
        echo = item.get("echo") or "pending"
        if delivery != "sent":
            echo_desc = f"not_delivered ({delivery})"
        elif echo == "replied":
            delay_str = cls._format_elapsed(float(item.get("echo_delay_seconds") or 0))
            reply_excerpt = item.get("echo_excerpt") or ""
            echo_desc = f'replied after {delay_str} ("{reply_excerpt}")' if reply_excerpt else f"replied after {delay_str}"
        elif echo == "unanswered_before_next":
            echo_desc = "no_reply_before_next_outreach"
        else:
            wait_str = cls._format_elapsed((now - sent_dt).total_seconds()) if sent_dt else "unknown"
            echo_desc = f"no_reply_yet ({wait_str} elapsed)"
        return f'- [{ts_label} -> {recipient}] "{excerpt}" -> echo: {echo_desc}'

    @classmethod
    def _format_held_ledger_line(cls, item: Dict[str, Any], *, now: datetime) -> str:
        held_dt = _parse_iso_dt(item.get("ts"))
        ts_label = held_dt.strftime("%Y-%m-%d %H:%M") if held_dt else "unknown"
        recipient = item.get("recipient") or "general"
        reason = item.get("reason") or ""
        status = item.get("status") or "open"
        if status == "open":
            wait_str = cls._format_elapsed((now - held_dt).total_seconds()) if held_dt else "unknown"
            aftermath = f"still_silent ({wait_str} elapsed, 0 exchanges since)"
        elif status == "person_spoke_first":
            delay_str = cls._format_elapsed(float(item.get("aftermath_delay_seconds") or 0))
            detail = item.get("aftermath_detail") or ""
            aftermath = (
                f'person_spoke_first after {delay_str} ("{detail}")'
                if detail else f"person_spoke_first after {delay_str}"
            )
        elif status == "followed_up":
            delay_str = cls._format_elapsed(float(item.get("aftermath_delay_seconds") or 0))
            aftermath = f"followed_up after {delay_str}"
        else:
            delay_str = cls._format_elapsed(float(item.get("aftermath_delay_seconds") or 0))
            detail = item.get("aftermath_detail") or ""
            aftermath = (
                f'{status} after {delay_str} ("{detail}")'
                if detail else f"{status} after {delay_str}"
            )
        return f'- [{ts_label} -> {recipient}] "{reason}" -> aftermath: {aftermath}'

    def _format_recipient_entry(
        self,
        contact: ContactEntry,
        *,
        ledger: Dict[str, Any],
        now: datetime,
    ) -> Dict[str, Any]:
        key = self._contact_key(contact.channel, contact.user_id)
        entry: Dict[str, Any] = {
            "recipient": key,
            "name": contact.target.get("sender_name") or contact.target.get("display_name") or contact.user_id,
        }
        inbound_dt = _parse_iso_dt(contact.last_seen)
        if inbound_dt is not None:
            entry["last_inbound_ago"] = f"{self._format_elapsed((now - inbound_dt).total_seconds())} ago"
        spoken_for = [
            item for item in (ledger.get("spoken") or [])
            if item.get("recipient") == key
        ]
        if spoken_for:
            last_item = spoken_for[-1]
            sent_dt = _parse_iso_dt(last_item.get("ts"))
            age = f"{self._format_elapsed((now - sent_dt).total_seconds())} ago" if sent_dt else "earlier"
            delivery = last_item.get("delivery") or "sent"
            echo = last_item.get("echo") or "pending"
            if delivery != "sent":
                entry["last_proactive"] = f"{age} (not_delivered: {delivery})"
            elif echo == "replied":
                entry["last_proactive"] = f"{age} (replied)"
            else:
                entry["last_proactive"] = f"{age} (no_reply_yet)"
        else:
            entry["last_proactive"] = "none"
        return entry

    def _format_reflection_cadence(self, *, now: datetime, new_external_count: int) -> str:
        event_noun = "event" if new_external_count == 1 else "events"
        if not self._has_reflected or self._last_reflection_at is None:
            return (
                f"Reflection cadence: first quiet moment since startup · "
                f"External activity in view: {new_external_count} {event_noun}."
            )
        elapsed = self._format_elapsed((now - self._last_reflection_at).total_seconds())
        last_ts = self._last_reflection_at.strftime("%Y-%m-%d %H:%M")
        if new_external_count == 0:
            return (
                f"Last reflection: {elapsed} ago ({last_ts}) · "
                "External environment since then: quiet (0 new external events)."
            )
        return (
            f"Last reflection: {elapsed} ago ({last_ts}) · "
            f"External environment since then: {new_external_count} new external {event_noun}."
        )

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        total_minutes = max(0, int(round(seconds / 60.0)))
        if total_minutes < 1:
            return "<1m"
        hours, minutes = divmod(total_minutes, 60)
        if hours == 0:
            return f"{minutes}m"
        days, rem_hours = divmod(hours, 24)
        if days > 0:
            return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"
        if minutes == 0:
            return f"{hours}h"
        return f"{hours}h {minutes}m"

    async def _apply_quiet_associative_drift(
        self,
        *,
        notebook_context: str,
        relationship_context: str,
    ) -> tuple[str, str]:
        """Surface one passing memory from older notes/relationships during quiet moments."""
        from ..handlers.memory import MemoryHandler

        memory_handler = getattr(self._agent, "memory_handler", None)
        note_store = getattr(self._agent, "note_store", None) or getattr(memory_handler, "note_store", None)
        list_notes = getattr(note_store, "list_notes", None)
        if inspect.iscoroutinefunction(list_notes):
            try:
                all_notes = await list_notes()
                live_notes = [n for n in (all_notes or []) if not getattr(n, "is_empty", False)]
                shown = [n for n in live_notes if f"({n.id})" in notebook_context]
                unseen = [n for n in live_notes if f"({n.id})" not in notebook_context]
                if unseen:
                    shown_ids = {n.id for n in shown}
                    linked_ids = {link for n in shown for link in getattr(n, "links", ())}
                    neighbours = [
                        n for n in unseen
                        if n.id in linked_ids or bool(set(getattr(n, "links", ())) & shown_ids)
                    ]
                    pool = neighbours or unseen
                    chosen = pool[self._drift_offset % len(pool)]
                    row = MemoryHandler._format_notebook_row(chosen)
                    drift_block = f"[Passing association from earlier notes]\n{row}"
                    notebook_context = f"{notebook_context}\n\n{drift_block}" if notebook_context else drift_block
            except Exception:
                self._logger.debug("Failed to collect associative notebook drift", exc_info=True)

        rel_store = getattr(self._agent, "relationship_store", None) or getattr(memory_handler, "relationship_store", None)
        list_keys = getattr(rel_store, "list_keys", None)
        get_rel_ctx = getattr(memory_handler, "get_relationship_context", None)
        if inspect.iscoroutinefunction(list_keys) and inspect.iscoroutinefunction(get_rel_ctx):
            try:
                all_keys = await list_keys()
                unseen_keys = [
                    key for key in (all_keys or [])
                    if f"[person: {key}]" not in relationship_context
                ]
                if unseen_keys:
                    chosen_key = unseen_keys[self._drift_offset % len(unseen_keys)]
                    drifted_card = (
                        await get_rel_ctx(
                            speaker_keys=[chosen_key],
                            max_cards=1,
                            include_routing_id=True,
                        )
                    ).strip()
                    if drifted_card:
                        drift_rel = f"[Passing recollection of someone you know]\n{drifted_card}"
                        relationship_context = (
                            f"{relationship_context}\n\n{drift_rel}" if relationship_context else drift_rel
                        )
            except Exception:
                self._logger.debug("Failed to collect associative relationship drift", exc_info=True)

        return notebook_context, relationship_context

    async def _collect_working_context(self):
        """Collect rolling working context summary if the agent provides one."""
        from ..working_context import WorkingContextView

        getter = getattr(self._agent, "_working_context_for_turn", None)
        if callable(getter):
            try:
                view = getter()
                if inspect.isawaitable(view):
                    view = await view
                if isinstance(view, WorkingContextView):
                    return view
            except Exception:
                self._logger.warning("Failed to collect working context for subconscious", exc_info=True)
        return WorkingContextView()

    @staticmethod
    def _extract_notebook_recall_query(
        memory_context: str = "",
        recent_messages: Optional[List[Any]] = None,
    ) -> str:
        """Build a focused query for notebook recall from recent daily diary and messages."""
        raw_memory = str(memory_context or "").strip()
        marker = "Recent daily diary:\n"
        if marker in raw_memory:
            daily_part = raw_memory.split(marker, 1)[1].strip()
        elif raw_memory.startswith("Longer-range diary summaries:\n"):
            daily_part = ""
        elif raw_memory in {"(no memory available)", "(no recent memory)", "(memory read failed)"}:
            daily_part = ""
        else:
            daily_part = raw_memory

        message_snippets: list[str] = []
        if isinstance(recent_messages, list):
            for msg in recent_messages[-6:]:
                content = getattr(msg, "content", None)
                if isinstance(content, str) and content.strip():
                    message_snippets.append(content.strip())

        parts = [part for part in (daily_part, "\n".join(message_snippets)) if part]
        if parts:
            return "\n\n".join(parts)
        return raw_memory

    @classmethod
    def _build_response_format(cls, contacts: List[ContactEntry]) -> Dict[str, Any]:
        valid_recipients = [cls._contact_key(c.channel, c.user_id) for c in contacts]
        action_enum = ["speak", "hold", "quiet"] if valid_recipients else ["hold", "quiet"]
        recipient_schema: Dict[str, Any] = (
            {
                "anyOf": [
                    {"type": "null"},
                    {"type": "string", "enum": valid_recipients},
                ]
            }
            if valid_recipients
            else {"type": "null"}
        )
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "subconscious_decision",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": action_enum},
                        "recipient": recipient_schema,
                        "text": {"type": ["string", "null"]},
                        "source_id": {"type": ["integer", "null"]},
                    },
                    "required": ["action", "recipient", "text", "source_id"],
                    "additionalProperties": False,
                },
            },
        }

    @staticmethod
    def _parse_subconscious_json(text: str) -> Dict[str, Any]:
        """Parse single-exit subconscious decision JSON from LLM output."""
        cleaned = text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.split("\n")
            end = None
            for i in range(len(lines) - 1, 0, -1):
                if lines[i].strip() == "```":
                    end = i
                    break
            if end is not None:
                cleaned = "\n".join(lines[1:end]).strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise SubconsciousOutputError("Invalid subconscious JSON") from exc
        if not isinstance(parsed, dict) or "action" not in parsed or (set(parsed) - _VALID_DECISION_KEYS):
            raise SubconsciousOutputError("Expected single-exit decision fields")

        action = parsed.get("action")
        if not isinstance(action, str) or action not in _VALID_ACTIONS:
            raise SubconsciousOutputError("action must be speak, hold, or quiet")

        raw_recipient = parsed.get("recipient")
        if raw_recipient is not None and not isinstance(raw_recipient, str):
            raise SubconsciousOutputError("recipient must be string or null")

        raw_text = parsed.get("text")
        if raw_text is not None and not isinstance(raw_text, str):
            raise SubconsciousOutputError("text must be string or null")

        source_id = parsed.get("source_id")
        if source_id is not None:
            if isinstance(source_id, str) and source_id.isascii() and source_id.isdecimal():
                source_id = int(source_id)
            if type(source_id) is not int or source_id <= 0:
                raise SubconsciousOutputError("Invalid result record ID")

        if action == "speak":
            recipient = raw_recipient.strip() if isinstance(raw_recipient, str) else ""
            body = raw_text.strip() if isinstance(raw_text, str) else ""
            if not recipient or not body:
                raise SubconsciousOutputError("speak requires non-empty recipient and text")
            return {
                "action": "speak",
                "recipient": recipient,
                "text": body,
                "source_id": source_id,
            }

        if action == "hold":
            body = raw_text.strip() if isinstance(raw_text, str) else ""
            if not body:
                raise SubconsciousOutputError("hold requires non-empty text")
            recipient = raw_recipient.strip() if isinstance(raw_recipient, str) and raw_recipient.strip() else None
            return {
                "action": "hold",
                "recipient": recipient,
                "text": body,
                "source_id": source_id,
            }

        # action == "quiet"
        if (isinstance(raw_recipient, str) and raw_recipient.strip()) or (isinstance(raw_text, str) and raw_text.strip()) or source_id is not None:
            raise SubconsciousOutputError("quiet must leave recipient, text, and source_id null")
        return {
            "action": "quiet",
            "recipient": None,
            "text": None,
            "source_id": None,
        }

    async def _collect_memory_context(self) -> str:
        """Collect recent memory for subconscious context."""
        memory_handler = getattr(self._agent, "memory_handler", None)
        if memory_handler is None:
            return "(no memory available)"
        try:
            ctx = memory_handler.get_subconscious_context()
            if inspect.isawaitable(ctx):
                ctx = await ctx
            return ctx.strip() if ctx else "(no recent memory)"
        except Exception:
            self._logger.warning("Failed to collect subconscious memory context", exc_info=True)
            return "(memory read failed)"

    async def _collect_notebook_context(self, memory_context: str = "") -> str:
        """Collect the notebook index as material for association."""
        memory_handler = getattr(self._agent, "memory_handler", None)
        if memory_handler is None or not callable(
            getattr(memory_handler, "get_notebook_context", None)
        ):
            return ""
        try:
            ctx = memory_handler.get_notebook_context(current_text=memory_context or "")
            if inspect.isawaitable(ctx):
                ctx = await ctx
        except Exception:
            self._logger.warning("Failed to collect notebook context", exc_info=True)
            return ""
        return ctx.strip() if isinstance(ctx, str) else ""

    async def _collect_relationship_context(self, contacts: List[ContactEntry], recent_messages: List[Any]) -> str:
        handler = getattr(self._agent, "memory_handler", None)
        if not callable(getattr(handler, "get_relationship_context", None)):
            return ""
        from ..handlers.memory import MemoryHandler

        people = MemoryHandler._extract_participants(list(reversed(recent_messages)))
        keys = list(dict.fromkeys([p["key"] for p in people] +
                                  [self._contact_key(c.channel, c.user_id) for c in contacts]))
        if not keys:
            return ""
        try:
            return await handler.get_relationship_context(
                speaker_keys=keys,
                max_cards=AgentConfig.RELATIONSHIP_SUBCONSCIOUS_MAX_CARDS,
                include_routing_id=True,
            )
        except Exception:
            self._logger.warning("Failed to collect relationship context", exc_info=True)
            return ""

    @staticmethod
    def _contact_key(channel: str, user_id: str) -> str:
        return f"{channel.strip().lower()}:{user_id.strip()}"

    async def _load_proactive_receipts(self, sources: List[str]) -> Dict[str, List[str]]:
        if not sources:
            return {}
        storage = getattr(self._agent, "message_storage", None)
        reader = getattr(storage, "list_proactive_receipts", None)
        if not callable(reader):
            return {}
        try:
            res = await asyncio.to_thread(reader, sources)
            return res if isinstance(res, dict) else {}
        except Exception:
            self._logger.debug("Failed to load proactive receipts", exc_info=True)
            return {}

    async def _deliver_once(
        self,
        delivery: SubconsciousDelivery,
        version: int,
        source_id: Optional[int],
    ) -> str:
        if source_id is not None and source_id not in self._source_ids:
            raise SubconsciousOutputError("Result record is outside the current context")
        storage = getattr(self._agent, "message_storage", None)
        if source_id is None or not hasattr(storage, "reserve_proactive_send"):
            await self._deliver_with_retries(delivery, expected_version=version)
            return "sent"
        recipient = self._contact_key(delivery.recipient.channel, delivery.recipient.user_id)
        source = str(source_id)
        if not await asyncio.to_thread(storage.reserve_proactive_send, recipient, source):
            return "already_attempted"
        try:
            await self._deliver_with_retries(delivery, expected_version=version)
        except (ValueError, DeliveryRejectedError, InterruptedError):
            await asyncio.to_thread(storage.finish_proactive_send, recipient, source, "rejected")
            raise
        except Exception:
            await asyncio.to_thread(storage.finish_proactive_send, recipient, source, "unknown")
            raise
        await asyncio.to_thread(storage.finish_proactive_send, recipient, source, "accepted")
        return "sent"

    async def _deliver_with_retries(self, delivery: SubconsciousDelivery, *, expected_version: int) -> None:
        """Deliver a subconscious message, retrying transient sink failures."""
        if self._delivery_sink is None:
            raise RuntimeError("Subconscious delivery sink is not configured")

        attempts = max(1, int(self._delivery_retries) + 1)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            if self._is_agent_busy() or self._request_version() != expected_version:
                raise InterruptedError("Foreground request interrupted subconscious delivery")
            try:
                result = self._delivery_sink(delivery)
                if inspect.isawaitable(result):
                    await result
                return
            except (ValueError, DeliveryUncertainError):
                raise
            except Exception as exc:
                if isinstance(exc, DeliveryRejectedError) and not exc.retryable:
                    raise
                last_error = exc
                if attempt >= attempts:
                    break
                self._logger.warning(
                    "Subconscious delivery attempt %s/%s failed; retrying",
                    attempt,
                    attempts,
                    exc_info=True,
                )
                delay = max(0.0, float(self._delivery_retry_delay_seconds))
                if delay:
                    await asyncio.sleep(delay * attempt)

        if last_error is not None:
            raise last_error

    @staticmethod
    def _normalize_deliverable_channels(channels: Optional[Iterable[str]]) -> set[str]:
        if channels is None:
            return set()
        return {str(channel).strip().lower() for channel in channels if str(channel).strip()}

    def _filter_deliverable_contacts(self, contacts: List[ContactEntry]) -> List[ContactEntry]:
        filtered: List[ContactEntry] = []
        for contact in contacts:
            if str(contact.channel or "").strip().lower() not in self._deliverable_channels:
                continue
            if self._contact_deliverable is not None:
                try:
                    if not self._contact_deliverable(contact):
                        continue
                except Exception:
                    self._logger.debug(
                        "contact_deliverable check failed for %s:%s",
                        contact.channel,
                        contact.user_id,
                        exc_info=True,
                    )
                    continue
            filtered.append(contact)
        return filtered
