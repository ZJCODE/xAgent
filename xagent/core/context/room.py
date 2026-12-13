"""Room evidence and separately labelled personal background."""
import asyncio
import json
import logging
import re
import sqlite3

from ...components.memory import NoteStore, RelationshipStore, human_display_name
from ...components.memory.markdown_files import paragraph_citations
from ...utils.credentials import redact_credentials
from ...schemas import MessageType, RoleType
from ..experience import relationship_key, storage_cursor
from ..inbox import is_scheduled_work
from .sharing import room_evidence

logger = logging.getLogger(__name__)


def _permitted(message):
    return (message.role == RoleType.USER and message.type == MessageType.MESSAGE
            and not is_scheduled_work(message.metadata)
            and message.metadata.get("memory_policy") != "never")


def _shared_facts(store, namespace, room, key):
    # Sharing is opt-in per room. Keep explicitly shared facts separate from personal context.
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


async def _remembered_facts(current, notes, storage):
    """Require live citations from this speaker in this exact room and application."""
    reader = getattr(storage, "evidence_by_ids", None)
    if not callable(reader):
        return []
    candidates = []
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
             if room_evidence(current, row, {current.sender_id})}
    return list(dict.fromkeys(body for body, refs in selected if valid.issuperset(refs)))[:6]


def room_key(current):
    """Accept only a verified room/channel binding from the current event."""
    meta = current.metadata
    sender = (current.sender_id or "").strip()
    namespace = meta.get("event_namespace")
    if (not sender or sender == "unknown" or not (current.room_name or "").strip() or not current.channel
            or not _permitted(current) or not meta.get("room_scoped")
            or not isinstance(namespace, str) or not namespace.startswith(current.channel + ":")
            or not namespace.partition(":")[2].strip()
            or (current.channel == "api" and meta.get("identity_verified") is not True)):
        return ""
    return relationship_key(current, sender)


async def room_people(current, store):
    """Resolve the speaker by ID and up to two unambiguous names in this utterance."""
    key = room_key(current)
    if not key:
        return []
    people = [(key, "speaker")]
    if not isinstance(store, RelationshipStore):
        return people
    text = (current.content or "").casefold()
    if not text:
        return people
    names = await store.display_names()
    speaker = store.primary_key(key)
    name = human_display_name(current.metadata.get("sender_name"), user_id=current.sender_id)
    if name:
        names.setdefault(name.casefold(), set()).add(speaker)
    matches = []
    for name, keys in names.items():
        if len(keys) != 1 or speaker in keys or name not in text:
            continue
        other = next(iter(keys))
        if other.startswith("feishu:") and not other.startswith(current.metadata["event_namespace"] + ":"):
            continue
        pattern = r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])"
        match = re.search(pattern, text)
        if match and (len(name) > 1 or name.isascii() or "@" + name in text):
            matches.append((match.start(), -len(name), other))
    end = -1
    for start, negative_length, other in sorted(matches):
        if start >= end and len(people) < 3:
            people.append((other, "mentioned"))
            end = start - negative_length
    return people


async def room_peers(current, store, people):
    """Constrain explicit group recall to people fixed by this event, never by tool input."""
    peers = []
    for key, _ in people:
        primary = store.primary_key(key) if isinstance(store, RelationshipStore) else key
        for identity in dict.fromkeys((key, primary)):
            channel, sender = RelationshipStore.split_key(identity)
            namespace = current.metadata["event_namespace"] if channel == current.channel else None
            if channel == "feishu":
                app, _, sender = sender.partition(":")
                namespace = f"feishu:{app}"
            if not sender or (channel == "api" and channel != current.channel):
                continue
            meta = {**current.metadata, "room_scoped": False, "event_namespace": namespace}
            peers.append(current.model_copy(update={
                "sender_id": sender, "channel": channel, "room_name": None, "metadata": meta,
            }))
    return peers


async def room_profile(current, store, *, storage=None, recent=None, notes=None):
    """Keep shared evidence distinguishable from the Agent's private impressions."""
    meta = current.metadata
    sender = (current.sender_id or "").strip()
    room = current.room_name
    namespace = meta.get("event_namespace")
    key = room_key(current)
    if not key:
        return {}
    profile = {}
    name = human_display_name(meta.get("sender_name"), user_id=sender, key=key)
    if name:
        profile["display_name"] = name[:80]
    if isinstance(store, RelationshipStore):
        private = []
        for person, relation in await room_people(current, store):
            try:
                card = await store.read_card(person)
            except (OSError, ValueError):
                continue
            if card and card.body:
                private.append({"relation": relation, "name": card.display_name,
                                "source": "private relationship", "impression": redact_credentials(card.body)[:1000]})
        if private:
            profile["private_background"] = private
        shared = await asyncio.to_thread(_shared_facts, store, namespace, room, key)
        if shared:
            profile["shared_in_this_room"] = shared
    try:
        facts = await _remembered_facts(current, notes, storage)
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
    return "Group context (private_background is confidential): " + json.dumps(
        profile, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
