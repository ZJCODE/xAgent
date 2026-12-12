from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional


@dataclass(frozen=True)
class RoomContextEntry:
    """A prompt-time transcript entry for scoped multi-participant chat."""

    speaker_label: str
    occurred_at: datetime
    text: str
    is_self: bool = False


def format_room_context(
    room_id: str,
    entries: Iterable[RoomContextEntry],
    *,
    room_name: Optional[str] = None,
) -> str:
    """Render a room-context block understood by the core prompt."""
    safe_room_id = sanitize_room_context_field(room_id)
    body = format_room_context_body(entries)
    if not safe_room_id or not body:
        return body

    safe_room_name = sanitize_room_context_field(room_name)
    header_lines = ["[room context]"]
    if safe_room_name:
        header_lines.append(f"room_name: {safe_room_name}")
    header_lines.append(f"room_id: {safe_room_id}")
    return "\n".join([*header_lines, "", body, "[/room context]"])


def format_room_context_body(entries: Iterable[RoomContextEntry]) -> str:
    """Render room-context lines ordered oldest to newest."""
    lines: list[str] = []
    for entry in sorted(entries, key=_room_context_sort_key):
        line = format_room_context_entry(entry)
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def format_room_context_entry(entry: RoomContextEntry) -> Optional[str]:
    """Render a single structured room-context entry."""
    speaker = "ME" if entry.is_self else sanitize_room_context_field(entry.speaker_label)
    text = " ".join((entry.text or "").split())
    if not speaker or not text:
        return None
    return f"{speaker} {format_room_context_timestamp(entry.occurred_at)}: {text}"


def format_room_context_timestamp(occurred_at: datetime) -> str:
    """Format an entry timestamp for room-context transcript lines."""
    return occurred_at.strftime("%Y-%m-%d %H:%M")


def sanitize_room_context_field(value: Optional[str]) -> Optional[str]:
    """Normalize structured transcript fields embedded in prompt markers."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    return normalized.replace("\n", " ").replace("]", "")


def _room_context_sort_key(entry: RoomContextEntry) -> float:
    return entry.occurred_at.timestamp()


def format_recipient_label(recipient_id: Optional[str], metadata: Optional[dict] = None) -> str:
    """Describe an explicit outbound addressee, without inferring one from nearby speech."""
    from ...components.memory import format_speaker_label

    sub = (metadata or {}).get("subconscious")
    recipient = sub.get("recipient") if isinstance(sub, dict) and sub.get("source") == "subconscious" else None
    recipient = recipient if isinstance(recipient, dict) else {}
    target = recipient.get("target") if isinstance(recipient.get("target"), dict) else {}
    user_id = str(recipient_id or recipient.get("user_id") or target.get("user_id") or "").strip()
    target_id = str(recipient.get("user_id") or target.get("user_id") or "").strip()
    name = str(target.get("sender_name") or target.get("display_name") or "") if user_id == target_id else ""
    return format_speaker_label(user_id, name) if user_id else ""


def format_experience_header(record: dict, timestamp: str | None, *, live: bool) -> str:
    """Render the attribution shared by conversational history and diary transcripts."""
    from ...components.memory import format_speaker_label
    from ..inbox import is_scheduled_work

    def clean(value) -> str:
        return sanitize_room_context_field(str(value) if value is not None else "") or ""

    time_marker = f"[timestamp={timestamp}]" if timestamp else ""
    metadata = record.get("metadata") or {}
    role = str(record.get("role", "unknown")).strip().lower()
    source = metadata.get("source")
    sender = record.get("sender_id")
    sender_name = str(metadata.get("sender_name") or "")
    label = format_speaker_label(sender if live else clean(sender), sender_name)
    speaker = "ME" if role == "assistant" else clean(label or role)
    if not live and not speaker:
        speaker = clean(role) or "unknown"

    if str(record.get("type")).strip().lower() == "context_event":
        if source == "subconscious" and record.get("role") == "assistant":
            return "[my private reflection]" + time_marker
        header = "[ambient context]" + time_marker
        if live and source == "device":
            for key in ("device_id", "event_type"):
                value = clean(metadata.get(key) or "")
                if value:
                    header += f"[{key}={value}]"
        show_sender = bool(sender or sender_name.strip()) if live else speaker != "ME"
        if speaker and show_sender:
            header += f"[from={speaker}]"
    elif is_scheduled_work(metadata):
        header = "[scheduled task]" + time_marker
        if target := clean(sender):
            header += f"[for={target}]"
    else:
        header = f"[speaker={speaker}]" + time_marker
        if str(record.get("role", "")).lower() == "assistant":
            recipient = clean(format_recipient_label(record.get("recipient_id"), metadata))
            if recipient:
                header += f"[to={recipient}]"

    channel = clean(record.get("channel"))
    if channel:
        header += f"[channel={channel}]"
    namespace = clean(metadata.get("event_namespace"))
    if namespace:
        header += f"[namespace={namespace}]"
    room = record.get("room_name")
    safe_room = clean(room)
    if safe_room or (live and room):
        header += f"[room={safe_room}]"
    return header
