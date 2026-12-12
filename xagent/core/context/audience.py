"""Trusted per-turn scope for built-in memory tools, inherited by tool tasks."""
import asyncio
import sqlite3
from time import monotonic
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ...components.memory.markdown_files import claim_paragraphs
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
        reader = getattr(self.storage, "evidence_by_ids", None)
        if not self.peers or not callable(reader):
            return NoteSnapshot(())
        # Limit work on user-edited notebooks. Missing evidence never grants access.
        ids = set()
        candidates = []
        for note in snapshot.notes:
            claims = note.source.get("claims") or {}
            paragraphs = claim_paragraphs(note.body)
            if not paragraphs or not all(claims.get(p) for p in paragraphs):
                continue
            refs = {i for p in paragraphs for i in claims[p]}
            if any(type(i) is not int or i <= 0 for i in refs) or len(ids | refs) > 800:
                continue
            ids.update(refs)
            candidates.append((note, refs, {p: claims[p] for p in paragraphs}))
        valid = {storage_cursor(m.metadata) for m in await reader(ids) if self.permits(m)}
        visible = [replace(n, source={"claims": citations}, links=())
                   for n, refs, citations in candidates if refs <= valid]
        return NoteSnapshot(tuple(visible))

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
