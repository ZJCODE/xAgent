"""Per-call memory access. Re-resolve references against the current turn and live evidence."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
import re

from ..components.memory import MarkdownMemory, NoteStore, RelationshipStore, diary_reader
from ..components.message import MessageStorage
from ..schemas import RoleType
from ..utils.credentials import redact_credentials
from ..utils.search_terms import normalize_terms, score_text
from .context.audience import active_scope
from .context.planner import Plan
from .context.ranking import excerpt
from .context.room import room_people, room_peers
from .context.sharing import conversation_visible
from .experience import relationship_key, storage_cursor
from .formatters.context import format_experience_header

SOURCES = ("messages", "diary", "notes", "relationships")
BUDGET = 6000


def _page(items, more=None):
    return {"status": "ok", "results": items, "next_cursor": more,
            "usage": "Private background."}


def _missing():
    return {"status": "not_found", "results": [], "next_cursor": None}


def _message(row):
    when = datetime.fromtimestamp(row.timestamp).isoformat(sep=" ", timespec="seconds")
    header = format_experience_header(row.to_experience_record(), None, live=False)
    return {"ref": f"messages:{storage_cursor(row.metadata)}", "date": when,
            "source": header, "text": redact_credentials(row.content)}


def _summary(note):
    return {"ref": "notes:" + note.id, "title": redact_credentials(note.title),
            "text": redact_credentials(" ".join(note.body.split()))[:240]}


def _redact_note(value):
    # Claims use the paragraph text itself as a key.
    if isinstance(value, dict):
        return {_redact_note(k): _redact_note(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_note(item) for item in value]
    return redact_credentials(value) if isinstance(value, str) else value


def _open_note(snapshot, key):
    if key.startswith("title:"):
        name = key[6:].strip().casefold()
        matches = [n for n in snapshot.notes if n.title.strip().casefold() == name]
        if len(matches) > 1:
            return {"status": "ambiguous", "results": [_summary(n) for n in matches[:20]], "total": len(matches)}
        note = matches[0] if matches else None
    else:
        note = snapshot.read(key)
    if not note:
        return _missing()
    neighbours = []
    for other in snapshot.neighbours(note, limit=3):
        outgoing = other.id in note.links
        incoming = note.id in other.links
        direction = "both" if outgoing and incoming else "outgoing" if outgoing else "incoming"
        neighbours.append({**_summary(other), "direction": direction})
    refs = [f"messages:{i}" for i in note.source.get("messages", ())]
    refs.extend(f"diary:{day}" for day in note.source.get("diary", ()))
    return {"status": "ok", "ref": "notes:" + note.id, "note": _redact_note(note.to_dict()),
            "evidence_refs": refs, "neighbours": neighbours}


@dataclass(frozen=True)
class MemoryAccess:
    """Stores are shared. No user selection or authorization survives a tool call."""
    memory: MarkdownMemory | None = None
    storage: MessageStorage | None = None
    notes: NoteStore | None = None
    relationships: RelationshipStore | None = None

    async def for_turn(self):
        scope = active_scope.get()
        if scope is None:
            return _Turn(self, None, None, None)
        stores = MemoryAccess(self.memory, scope.storage, self.notes, scope.relationships or self.relationships)
        if scope.room:
            people = await room_people(scope.room, stores.relationships)
            peers = await room_peers(scope.room, stores.relationships, people)
            keys = [key for key, _ in people]
        else:
            peers = scope.peers
            keys = [scope.speaker] if scope.speaker else []
        if not peers:
            raise PermissionError("Memory is unavailable for this turn.")
        return _Turn(stores, scope, peers, keys)


class _Turn:
    def __init__(self, stores, scope, peers, keys):
        self.stores = stores
        self.scope = scope
        self.room = scope.room if scope else None
        self.peers = peers
        self.keys = keys
        self.participants = {p.sender_id for p in peers or () if self.room and p.channel == self.room.channel
                             and p.metadata.get("event_namespace") == self.room.metadata.get("event_namespace")}

    async def notebook(self):
        snapshot = await self.stores.notes.snapshot()
        return await self.scope.notes(snapshot, participants=self.participants) if self.scope else snapshot

    async def portraits(self):
        store = self.stores.relationships
        if store is None:
            return []
        return await store.read_cards(self.keys if self.keys is not None else await store.list_keys())

    def visible(self, row):
        if any(storage_cursor(p.metadata) == storage_cursor(row.metadata) for p in self.peers or ()):
            return False
        return conversation_visible(row, self.peers, self.room)

    async def window(self, number):
        """Find a live anchor first. A rejected anchor must never reveal its neighbours."""
        if not self.stores.storage or not re.fullmatch(r"[1-9][0-9]{0,18}", number):
            return []
        anchor = int(number)
        if anchor >= 2**63:
            return []
        rows = await self.stores.storage.evidence_by_ids(range(max(1, anchor-12), min(2**63, anchor+13)))
        rows = sorted((r for r in rows if self.visible(r)), key=lambda r: storage_cursor(r.metadata))
        target = next((r for r in rows if storage_cursor(r.metadata) == anchor), None)
        if target is None:
            return []

        def conversation(r):
            partner = r.recipient_id if r.role == RoleType.ASSISTANT else r.sender_id
            return r.channel, r.metadata.get("event_namespace"), r.room_name, partner

        rows = [r for r in rows if conversation(r) == conversation(target)]
        index = rows.index(target)
        return rows[max(0, index-2):index+3]

    async def diary_quote(self, row):
        """A calendar page has no speaker ACL. A room can recover just a corroborated passage."""
        if not self.stores.memory or row.role != RoleType.USER or len(row.content.strip()) < 10:
            return None
        day = datetime.fromtimestamp(row.timestamp).date()
        part = await asyncio.to_thread(diary_reader.quoted_paragraph, self.stores.memory, day, row.content.strip())
        if part:
            return {"ref": f"diary:{day}#messages:{storage_cursor(row.metadata)}",
                    "date": str(day), "text": part}
        return None

    async def read(self, ref, limit, cursor):
        source, _, key = ref.partition(":")
        if not key or source not in SOURCES:
            return _missing()
        if source == "notes" and self.stores.notes:
            return _open_note(await self.notebook(), key)
        if source == "relationships":
            for card in await self.portraits():
                if card.key == key:
                    return _page([{"ref": ref, "name": card.display_name, "date": card.updated,
                                   "text": redact_credentials(card.body)}])
        if source == "messages":
            rows = await self.window(key)
            if not rows:
                return _missing()
            # Always put the requested record first, even for limit=1 or a very long reply.
            rows.sort(key=lambda r: storage_cursor(r.metadata) != int(key))
            def parts():
                for row in rows:
                    item = _message(row)
                    for i, part in enumerate(diary_reader.chunks(item["text"], 4800), 1):
                        yield {**item, "text": part, "part": i}
            return _bounded(parts(), cursor, limit)
        if source == "diary" and self.stores.memory:
            if "#messages:" in key:
                number = key.partition("#messages:")[2]
                for row in await self.window(number):
                    if str(storage_cursor(row.metadata)) == number:
                        quote = await self.diary_quote(row)
                        if quote and quote["ref"] == ref:
                            return _page([quote])
            elif not self.room:
                items, more = await asyncio.to_thread(
                    diary_reader.browse, self.stores.memory, key, cursor, limit, BUDGET)
                return _page(items, more) if items else _missing()
        return _missing()

    async def search(self, query, source, person, calendar, limit, cursor):
        terms = list(dict.fromkeys(t.casefold() for t in normalize_terms(query)))
        lower, upper = diary_reader.selection(calendar)
        sources = set(SOURCES) if source == "all" else {source}
        if not sources.issubset(SOURCES):
            raise ValueError("Unknown memory source.")
        peers = self.peers
        people = self.stores.relationships
        key = None
        if person:
            sources &= {"messages", "relationships"}
            if not sources:
                raise ValueError("person applies to conversations and portraits.")
            if people:
                matches = (await people.display_names()).get(person.casefold(), set())
                if len(matches) > 1:
                    raise ValueError("Ambiguous person. Use their exact ID.")
                if matches:
                    key = next(iter(matches))
                    if peers is not None:
                        peers = [p for p in peers if people.primary_key(relationship_key(p, p.sender_id)) == key]
        hits = []
        plan = Plan(tuple(terms), None)
        count = cursor + limit + 1

        def add(score, item, order=0):
            if terms and not score:
                return
            size = 200 if item["ref"].startswith("messages:") else 360
            item["text"] = excerpt(redact_credentials(item["text"]), plan, size)
            hits.append((score, item.get("date", ""), order, item))

        if "diary" in sources and self.stores.memory and not self.room:
            results = await asyncio.to_thread(diary_reader.search, self.stores.memory, lower, upper, terms, count)
            for score, day, index, ref, text in results:
                add(score, {"ref": ref, "date": str(day), "text": text}, index)
        if self.stores.storage and ("messages" in sources or (self.room and "diary" in sources)):
            rows = await self.stores.storage.conversation_matches(
                terms, lower, upper, peers, count, "" if key and peers is not None else person, room=self.room)
            for score, stamp, number, row in rows:
                if "messages" in sources:
                    add(score, _message(row), number)
                if self.room and "diary" in sources and terms:
                    quote = await self.diary_quote(row)
                    if quote:
                        add(score_text(quote["text"], terms), quote)
        if "notes" in sources and self.stores.notes:
            snapshot = await self.notebook()
            for note in snapshot.search(terms, limit=len(snapshot.notes)):
                try:
                    day = datetime.strptime(note.id[:8], "%Y%m%d").date()
                except ValueError:
                    continue
                if lower <= day <= upper:
                    score = score_text(" ".join((note.title, *note.keys, note.body)), terms)
                    add(score, {**_summary(note), "date": str(day), "text": note.body}, int(note.id))
        if "relationships" in sources:
            for card in await self.portraits():
                if person and not (card.key == key or person.casefold() in
                                   (card.key.casefold(), card.user_id.casefold(), card.display_name.casefold())):
                    continue
                if calendar and not (str(lower) <= card.updated <= str(upper)):
                    continue
                score = score_text(card.display_name + " " + card.body, terms)
                add(score, {"ref": "relationships:" + card.key, "name": card.display_name,
                            "date": card.updated, "text": card.body})
        hits.sort(key=lambda hit: hit[:3], reverse=True)
        result = _bounded((h[3] for h in hits), cursor, limit)
        if self.scope and self.scope.report is not None:
            report = self.scope.report
            report["searches"] = report.get("searches", 0) + 1
            report["search_hits"] = report.get("search_hits", 0) + len(result["results"])
        return result


def _bounded(items, cursor, limit):
    results = []
    remaining = BUDGET
    seen = set()
    for item in items:
        key = (item["ref"], item.get("part"))
        if key in seen:
            continue
        seen.add(key)
        if len(seen) <= cursor:
            continue
        if len(results) >= limit or len(item["text"]) > remaining:
            return _page(results, cursor + len(results))
        results.append(item)
        remaining -= len(item["text"])
    return _page(results)
