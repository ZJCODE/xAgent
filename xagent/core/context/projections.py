"""Select corroborated judgments without exposing unrelated paragraphs."""
import asyncio
from datetime import datetime
from html import escape

from ...components.memory import MarkdownMemory, NoteStore, RelationshipStore
from ..experience import relationship_key, storage_cursor


async def related_judgments(handler, current, rows, query, existing):
    """Require every citation to belong to this turn's verified source set."""
    ids = {storage_cursor(row.metadata) for row in rows}
    terms = query.direct
    notes = getattr(handler, "note_store", None)
    cards = getattr(handler, "relationship_store", None)
    diary = getattr(handler, "memory", None)
    results = []
    seen = set()

    def add(kind, body, refs):
        if not refs or not set(refs) <= ids or not body or len(body) > 600:
            return
        if body in existing or body in seen or not any(t in body.casefold() for t in terms):
            return
        seen.add(body)
        citations = ", ".join(f"messages:{source}" for source in refs)
        results.append(f"{kind} ({citations}): {escape(body)}")

    key = relationship_key(current, current.sender_id)
    if key and isinstance(cards, RelationshipStore):
        card = await cards.read_card(key)
        if card:
            for claim in card.claims:
                add("Relationship", claim.body, claim.messages)
    if isinstance(notes, NoteStore) and terms:
        for note in await notes.search(terms, limit=5):
            for body, refs in note.source.get("claims", {}).items():
                if body in note.body:
                    add("Note " + escape(note.id), body, refs)
    # A diary has no per-paragraph audience. Confirm dates of exact quotes only.
    if isinstance(diary, MarkdownMemory):
        for row in rows[:2]:
            day = datetime.fromtimestamp(row.timestamp).date()
            path = diary.daily_path(day)
            if len(row.content) >= 10 and row.content in await diary.read_file(path):
                results.append(f"Diary {day.isoformat()} also records messages:{storage_cursor(row.metadata)}.")
    return results[:4]


async def enrich(handler, current, rows, query, existing, remaining):
    if not rows or handler is None or remaining <= 0:
        return []
    try:
        return await asyncio.wait_for(
            related_judgments(handler, current, rows, query, existing), remaining)
    except (OSError, ValueError, TypeError, asyncio.TimeoutError):
        return []
