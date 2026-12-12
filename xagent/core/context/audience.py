"""Trusted per-turn scope for built-in memory tools, inherited by tool tasks."""
import asyncio
import sqlite3
from time import monotonic
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ...components.memory.markdown_files import claim_paragraphs, paragraph_citations, read_source
from ...components.memory.note_memory import NoteSnapshot
from ..experience import relationship_key, storage_cursor
from .sharing import eligible, linked_audiences, same_audience

active_scope = ContextVar("memory_tool_scope", default=None)


@contextmanager
def memory_scope(message, storage, relationships, handler=None, report=None):
    peers = [message, *linked_audiences(message, relationships)] if eligible(message) else []
    speaker = ""
    if peers and (message.channel != "api" or message.metadata.get("identity_verified") is True):
        speaker = relationship_key(message, message.sender_id.strip())
        if speaker and callable(getattr(relationships, "primary_key", None)):
            speaker = relationships.primary_key(speaker)
    token = active_scope.set(MemoryScope(storage, peers, handler, report, speaker))
    try:
        yield
    finally:
        active_scope.reset(token)


@dataclass
class MemoryScope:
    storage: object
    peers: list
    handler: object = None
    report: dict | None = None
    speaker: str = ""

    def permits(self, row):
        return any(same_audience(peer, row) for peer in self.peers)

    async def cards(self, cards):
        """A private turn can use only the resolved speaker's own card."""
        for card in cards:
            if self.speaker and card.key == self.speaker:
                if self.report is not None:
                    self.report["direct_card_claims"] = len(card.claims)
                return [card]
        return []

    async def notes(self, snapshot):
        """Diary-only cards belong to the notebook. Check explicit message audiences."""
        if not self.peers:
            return NoteSnapshot(())

        # NoteStore already combines paragraph and document references.
        reader = getattr(self.storage, "evidence_by_ids", None)
        valid = set()
        if callable(reader):
            ids = list({ref for note in snapshot.notes for ref in note.source.get("messages", ())})
            for start in range(0, len(ids), 800):
                rows = await reader(ids[start:start + 800])
                valid.update(storage_cursor(m.metadata) for m in rows if self.permits(m))

        visible = []
        for note in snapshot.notes:
            source = note.source
            if "claims" not in source:
                refs = source.get("messages")
                if (refs and valid.issuperset(refs)) or (not refs and source.get("diary")):
                    visible.append(note)
                continue

            claims = paragraph_citations(note.body, source)
            legacy = source.get("legacy_messages")
            allow_legacy = valid.issuperset(legacy) if legacy else bool(source.get("diary"))
            parts = claim_paragraphs(note.body)
            kept = [part for part in parts
                    if (valid.issuperset(claims[part]) if part in claims else allow_legacy)]
            if not kept:
                continue
            if len(kept) == len(parts):
                visible.append(note)
                continue

            body = "\n\n".join(kept)
            provenance = {"claims": {part: claims[part] for part in kept if part in claims}}
            if any(part not in claims for part in kept):
                provenance.update(legacy_messages=legacy, diary=source.get("diary"))
            # A mixed card's title and trigger keys may describe a hidden paragraph.
            keys = tuple(key for key in note.keys if key.casefold() in body.casefold())
            links = tuple(link for link in note.links if f"[[{link}]]" not in note.body or f"[[{link}]]" in body)
            visible.append(replace(note, body=body, title=kept[0][:80], keys=keys,
                                   links=links, source=read_source(provenance, body)))
        visible_ids = {note.id for note in visible}
        return NoteSnapshot(tuple(
            replace(note, links=tuple(link for link in note.links if link in visible_ids))
            for note in visible
        ))

    async def search(self, terms, date):
        if self.report is not None:
            self.report["searches"] = self.report.get("searches", 0) + 1
        search = getattr(self.storage, "recall_history", None)
        if not callable(search) or not self.peers or not (terms or date):
            return ""
        period = None
        if date:
            dates = date.split(" to ", 1)
            start, end = (datetime.strptime(value.strip(), "%Y-%m-%d")
                          for value in (dates[0], dates[-1]))
            period = start.timestamp(), (end + timedelta(days=1)).timestamp()
        from .budget import estimate
        from .planner import Plan, keywords
        from .ranking import excerpt
        query = Plan(keywords(terms), period)
        deadline = monotonic() + .3
        matches = []
        for peer in self.peers:
            if len(matches) >= 40 or monotonic() >= deadline:
                break
            try:
                rows = await asyncio.wait_for(
                    search(peer, query.direct, period, limit=40 - len(matches),
                           excluded=[storage_cursor(peer.metadata)], deadline=deadline),
                    deadline - monotonic())
            except (TimeoutError, OSError, sqlite3.Error):
                break
            matches.extend(row for row in rows if same_audience(peer, row) and row.content)
        lines = []
        for m in matches[:10]:
            line = (f"{datetime.fromtimestamp(m.timestamp):%Y-%m-%d} messages:{storage_cursor(m.metadata)} "
                    f"{m.channel}/{m.sender_id}: {excerpt(m.content, query, 600)}")
            if estimate("\n".join([*lines, line])) > 3000:
                break
            lines.append(line)
        from .projections import enrich
        if self.report is not None:
            self.report["search_hits"] = self.report.get("search_hits", 0) + len(lines)
        existing = "\n".join(lines)
        additions = await enrich(self.handler, self.peers[0], matches[:len(lines)], query,
                                  existing, deadline - monotonic())
        for item in additions:
            if estimate("\n".join([*lines, item])) <= 3000:
                lines.append(item)
        return "\n".join(lines)
