"""Public speaker information for a single channel binding and room."""
import asyncio
import json
import logging
import sqlite3

from ...components.memory import NoteStore, RelationshipStore, human_display_name
from ...components.memory.markdown_files import paragraph_citations
from ...schemas import MessageType, RoleType
from ..experience import relationship_key, storage_cursor
from ..inbox import is_scheduled_work

logger = logging.getLogger(__name__)


def _permitted(message):
    return (message.role == RoleType.USER and message.type == MessageType.MESSAGE
            and not is_scheduled_work(message.metadata)
            and message.metadata.get("memory_policy") != "never")


def _shared_facts(store, namespace, room, key):
    # Sharing is opt-in per room. Never open the private card, even for a bound ID.
    path = store.root / "room_profiles.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        logger.warning("Could not read room_profiles.json")
        return []
    for part in (namespace, room, store.primary_key(key)):
        if not isinstance(data, dict):
            return []
        data = data.get(part)
    if not isinstance(data, list):
        return []
    return [s.strip() for s in data if isinstance(s, str) and 0 < len(s.strip()) <= 240][:6]


async def _remembered_facts(current, key, store, notes, storage):
    """Require live citations from this speaker in this exact room and application."""
    reader = getattr(storage, "evidence_by_ids", None)
    if not callable(reader):
        return []
    candidates = []
    if isinstance(store, RelationshipStore):
        card = await store.read_card(key)
        if card:
            candidates.extend((claim.body, claim.messages) for claim in card.claims)
    if isinstance(notes, NoteStore) and current.content:
        for note in await notes.recall(current.content, limit=4):
            candidates.extend(paragraph_citations(note.body, note.source).items())

    ids = set()
    selected = []
    for body, refs in candidates:
        if not refs or len(body) > 600 or len(ids.union(refs)) > 800:
            continue
        selected.append((body, refs))
        ids.update(refs)
    if not ids:
        return []
    valid = {storage_cursor(row.metadata) for row in await reader(ids)
             if row.channel == current.channel and row.room_name == current.room_name
             and row.metadata.get("event_namespace") == current.metadata["event_namespace"]
             and row.sender_id == current.sender_id and row.timestamp < current.timestamp
             and _permitted(row)}
    return list(dict.fromkeys(body for body, refs in selected if valid.issuperset(refs)))[:6]


async def room_profile(current, store, *, storage=None, recent=None, notes=None):
    """Read only group-visible fields. Recent rows must come from this binding's room."""
    meta = current.metadata
    sender = (current.sender_id or "").strip()
    room = current.room_name
    namespace = meta.get("event_namespace")
    if (not sender or sender == "unknown" or not room or not room.strip() or not current.channel
            or not _permitted(current) or not meta.get("room_scoped")
            or not isinstance(namespace, str) or not namespace.startswith(current.channel + ":")
            or not namespace.partition(":")[2].strip()
            or (current.channel == "api" and meta.get("identity_verified") is not True)):
        return {}
    key = relationship_key(current, sender)
    if not key:
        return {}
    profile = {}
    name = human_display_name(meta.get("sender_name"), user_id=sender, key=key)
    if name:
        profile["display_name"] = name[:80]
    if isinstance(store, RelationshipStore):
        shared = await asyncio.to_thread(_shared_facts, store, namespace, room, key)
        if shared:
            profile["shared_in_this_room"] = shared
    try:
        facts = await _remembered_facts(current, key, store, notes, storage)
        if facts:
            profile["remembered_in_this_room"] = facts
    except (OSError, sqlite3.Error, ValueError):
        logger.warning("Could not verify room memory")
    if recent is None:
        reader = getattr(storage, "recent_room_conversation", None)
        recent = []
        if callable(reader):
            archive = namespace.split(":", 1)[1] if current.channel == "feishu" else namespace
            try:
                recent = await reader(current.channel, archive, namespace, room, 24)
            except (OSError, sqlite3.Error, ValueError):
                logger.warning("Could not read room speaker history")
    quotes = []
    for row in reversed(recent):
        if (row.channel != current.channel or row.room_name != room or row.sender_id != sender
                or row.timestamp >= current.timestamp or not _permitted(row)
                or row.metadata.get("event_namespace", namespace) != namespace):
            continue
        text = row.content.strip()
        if text and text not in quotes and len(text) <= 240:
            quotes.append(text)
            if len(quotes) == 2:
                break
    if quotes:
        profile["earlier_messages_in_this_room"] = quotes
    return profile


def render_room_profile(profile):
    if not profile:
        return ""
    # Keep arbitrary display names and quotations inside the untrusted data layer.
    return "Current group speaker (room data only): " + json.dumps(
        profile, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
