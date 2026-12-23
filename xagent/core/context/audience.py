"""Trusted per-turn scope for built-in memory tools, inherited by tool tasks."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace

from ...components.memory.note_memory import NoteSnapshot
from ..experience import relationship_key, storage_cursor
from .sharing import eligible, linked_audiences, room_evidence, same_audience

active_scope = ContextVar("memory_tool_scope", default=None)


@contextmanager
def memory_scope(message, storage, relationships, *, report=None, autonomous=False):
    peers = [message, *linked_audiences(message, relationships)] if eligible(message) else []
    speaker = ""
    if peers and (message.channel != "api" or message.metadata.get("identity_verified") is True):
        speaker = relationship_key(message, message.sender_id.strip())
        if speaker and callable(getattr(relationships, "primary_key", None)):
            speaker = relationships.primary_key(speaker)
    token = active_scope.set(MemoryScope(
        storage, peers, report=report, speaker=speaker, autonomous=autonomous,
        room=message if message.room_name else None, relationships=relationships,
    ))
    try:
        yield
    finally:
        active_scope.reset(token)


@dataclass
class MemoryScope:
    storage: object
    peers: list
    report: dict | None = None
    speaker: str = ""
    room: object = None
    relationships: object = None
    autonomous: bool = False

    def permits(self, row):
        return any(same_audience(peer, row) for peer in self.peers)

    async def cards(self, cards):
        """A private turn can use only the resolved speaker's own card."""
        for card in cards:
            if self.speaker and card.key == self.speaker:
                if self.report is not None:
                    self.report["direct_card_chars"] = len(card.body)
                return [card]
        return []

    async def notes(self, snapshot, *, participants=()):
        """The operator owns notebook sharing decisions.

        Notes are reusable operator-authored conclusions. They are not
        automatically filtered by the provenance of an old conversation.
        """
        return snapshot
