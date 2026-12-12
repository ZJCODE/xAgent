"""Trusted per-turn scope for built-in memory tools, inherited by tool tasks."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import os

from ...components.memory.markdown_files import claim_paragraphs
from ...components.memory.note_memory import NoteSnapshot
from ..experience import storage_cursor
from .sharing import eligible, linked_audiences, same_audience

active_scope = ContextVar("memory_tool_scope", default=None)


@contextmanager
def memory_scope(message, storage, relationships):
    scope = None
    if os.getenv("XAGENT_CONTEXT_MODE") == "dynamic":
        peers = [message, *linked_audiences(message, relationships)] if eligible(message) else []
        scope = MemoryScope(storage, peers)
    token = active_scope.set(scope)
    try:
        yield
    finally:
        active_scope.reset(token)


@dataclass
class MemoryScope:
    storage: object
    peers: list

    def permits(self, row):
        return any(same_audience(peer, row) for peer in self.peers)

    async def cards(self, cards):
        reader = getattr(self.storage, "evidence_by_ids", None)
        if not self.peers or not callable(reader):
            return []
        ids = sorted({i for card in cards for c in card.claims for i in c.messages}, reverse=True)[:800]
        valid = {storage_cursor(m.metadata) for m in await reader(ids) if self.permits(m)}
        result = []
        for card in cards:
            claims = [c for c in card.claims if c.messages and set(c.messages) <= valid]
            if claims:
                result.append(replace(card, claims=claims))
        return result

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
        search = getattr(self.storage, "recall_history", None)
        if not callable(search) or not self.peers or not (terms or date):
            return ""
        period = None
        if date:
            dates = date.split(" to ", 1)
            start, end = (datetime.strptime(value.strip(), "%Y-%m-%d")
                          for value in (dates[0], dates[-1]))
            period = start.timestamp(), (end + timedelta(days=1)).timestamp()
        matches = []
        for peer in self.peers:
            for row in await search(peer, tuple(terms), period):
                if not same_audience(peer, row) or not row.content:
                    continue
                if period and not period[0] <= row.timestamp < period[1]:
                    continue
                if terms and not any(t.casefold() in row.content.casefold() for t in terms):
                    continue
                if storage_cursor(row.metadata) != storage_cursor(peer.metadata):
                    matches.append(row)
        matches.sort(key=lambda m: m.timestamp, reverse=True)
        return "\n".join(
            f"{datetime.fromtimestamp(m.timestamp):%Y-%m-%d} messages:{storage_cursor(m.metadata)} "
            f"{m.channel}/{m.sender_id}: {m.content[:600]}" for m in matches[:20])[:6000]
