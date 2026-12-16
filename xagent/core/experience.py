"""Interpret stored messages for prompt history, diaries and derived memory."""

from collections.abc import Iterable

from ..components.memory import RelationshipStore, human_display_name
from ..schemas import Message, MessageType, RoleType
from .config import AgentConfig
from .inbox import is_scheduled_work


def storage_cursor(metadata: object) -> int | None:
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get(AgentConfig.MESSAGE_STORAGE_CURSOR_KEY)
    try:
        cursor = int(raw)
    except (TypeError, ValueError):
        return None
    return cursor if cursor > 0 else None


def is_routine_event(metadata: dict) -> bool:
    category = str(metadata.get("event_type", "observation")).lower()
    return category in {"heartbeat", "ping", "sensor_tick", "presence_tick"}


def is_memory_worthy(message: Message) -> bool:
    if message.type == MessageType.MESSAGE:
        return bool(message.experience_content().strip())
    if message.type != MessageType.CONTEXT_EVENT:
        return False

    metadata = message.metadata or {}
    policy = str(metadata.get("memory_policy", "auto")).lower()
    if policy == "never":
        return False
    if policy == "always" or metadata.get("memory_worthy") is True:
        return True

    return not is_routine_event(metadata) and bool(message.content.strip())


def is_diary_trigger_message(message: Message) -> bool:
    """True for substantive experience records that count toward diary batch cadence.

    Preface status lines and attachment-only assistant receipts remain in storage
    and transcripts for context, but should not inflate message counts and chop
    active tasks into premature diary slices.
    """
    if not is_memory_worthy(message):
        return False
    metadata = message.metadata or {}
    if str(metadata.get("turn_phase") or "").strip().lower() == "preface":
        return False
    if (
        message.type == MessageType.MESSAGE
        and message.role == RoleType.ASSISTANT
        and not (message.content or "").strip()
    ):
        return False
    return True


def relationship_key(message: Message, user_id: str) -> str:
    """Use the same person key for writing a card and reading it back."""
    channel = (message.channel or "").strip()
    if not channel or not user_id or not user_id.strip():
        return ""
    if channel == "feishu":
        namespace = (message.metadata or {}).get("event_namespace")
        if not isinstance(namespace, str) or not namespace.startswith("feishu:"):
            return ""
        app = namespace.removeprefix("feishu:").strip()
        if not app or ":" in app:
            return ""
        user_id = f"{app}:{user_id}"
    return RelationshipStore.make_key(channel, user_id)


def participant(message: Message) -> dict | None:
    metadata = message.metadata or {}
    channel = (message.channel or "").strip()
    if not channel or is_scheduled_work(metadata):
        return None
    if message.type == MessageType.MESSAGE and message.role == RoleType.USER:
        user_id = (message.sender_id or "").strip()
        name = metadata.get("sender_name")
    elif message.type == MessageType.CONTEXT_EVENT and metadata.get("source") not in {
        "device", "subconscious", "scheduled_task",
    }:
        user_id = str(metadata.get("speaker_id") or "").strip()
        name = metadata.get("speaker_name") or metadata.get("sender_name")
    else:
        return None
    if not user_id:
        return None
    key = relationship_key(message, user_id)
    if not key:
        return None
    return {
        "key": key,
        "display_name": human_display_name(name, user_id=user_id, key=key),
        "channel": channel,
        "user_id": user_id,
    }


def participants(messages: Iterable[Message]) -> list[dict]:
    people = {}
    for message in messages:
        person = participant(message)
        if person and (person["key"] not in people or person["display_name"]):
            people[person["key"]] = person
    return list(people.values())
