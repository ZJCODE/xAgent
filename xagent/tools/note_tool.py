"""Find notebook cards, then open a card and follow its references."""

from typing import Optional

from xagent.components.memory.note_memory import Note, NoteSnapshot, NoteStore
from xagent.core.config import AgentConfig
from xagent.utils.search_terms import normalize_terms
from xagent.utils.tool_decorator import function_tool

_SEARCH_DEFAULT_LIMIT = 8
_SEARCH_MAX_LIMIT = 20
_NEIGHBOUR_LIMIT = 3


async def _visible_snapshot(store):
    from xagent.core.context.audience import active_scope
    scope = active_scope.get()
    snapshot = await store.snapshot()
    return await scope.notes(snapshot) if scope is not None else snapshot


def note_summary(note: Note) -> dict:
    text = " ".join(note.body.split())
    limit = AgentConfig.NOTEBOOK_SNIPPET_MAX_CHARS
    return {
        "id": note.id,
        "title": note.title,
        "snippet": text[:limit].rstrip() + ("..." if len(text) > limit else ""),
    }


def _related_summaries(snapshot: NoteSnapshot, note: Note) -> list[dict]:
    summaries = []
    for neighbour in snapshot.neighbours(note, limit=_NEIGHBOUR_LIMIT):
        outgoing = neighbour.id in note.links
        incoming = note.id in neighbour.links
        summaries.append({
            **note_summary(neighbour),
            "direction": "both" if outgoing and incoming else "outgoing" if outgoing else "incoming",
        })
    return summaries


async def related_summaries(store: NoteStore, note: Note) -> list[dict]:
    return _related_summaries(await store.snapshot(), note)


def create_search_note_tool(store: NoteStore):
    @function_tool(
        name="search_note",
        description=(
            "Find notebook cards by concrete words or short phrases. Returns ids, "
            "titles and short summaries; open a card with read_note for its full "
            "conclusion, sources and references. Open a known id or exact title "
            "directly with read_note. An empty query browses recent cards."
        ),
        param_descriptions={
            "query": "Verbatim words or phrases, e.g. [\"SQLite\", \"offline\"]. Empty browses recent cards.",
            "limit": f"Maximum results, up to {_SEARCH_MAX_LIMIT}.",
        },
    )
    async def search_note(query: Optional[list[str]] = None, limit: int = _SEARCH_DEFAULT_LIMIT) -> dict:
        resolved_limit = max(1, min(int(limit or _SEARCH_DEFAULT_LIMIT), _SEARCH_MAX_LIMIT))
        snapshot = await _visible_snapshot(store)
        notes = snapshot.search(terms=normalize_terms(query), limit=resolved_limit)
        return {"notes": [note_summary(note) for note in notes], "total": len(snapshot.notes)}

    return search_note


def create_read_note_tool(store: NoteStore):
    @function_tool(
        name="read_note",
        description=(
            "Open a notebook card by id or exact title. On success, note.body is the complete text. "
            "Answer from it when it supplies the requested facts. Search further when information "
            "is missing or the task calls for other evidence. The result includes source records for cited judgments and "
            "up to three linked card summaries with their directions. Read a linked id for its full text."
        ),
        param_descriptions={
            "note_id": "The 12-digit id of the card to open.",
            "title": "Exact card title when its id is unknown. Duplicate titles return candidates.",
        },
    )
    async def read_note(note_id: Optional[str] = None, title: Optional[str] = None) -> dict:
        snapshot = await _visible_snapshot(store)
        if note_id or not title:
            note = snapshot.read(str(note_id or "").strip())
            if note is None:
                return {"status": "not_found", "message": f"No note with id {note_id}."}
        else:
            target = title.strip().casefold()
            matches = [card for card in snapshot.notes if card.title.strip().casefold() == target]
            if not matches:
                return {"status": "not_found", "message": f"No note titled {title}. Use search_note for keywords."}
            if len(matches) > 1:
                return {
                    "status": "ambiguous",
                    "notes": [note_summary(card) for card in matches[:_SEARCH_MAX_LIMIT]],
                    "total": len(matches),
                }
            note = matches[0]
        return {"status": "ok", "note": note.to_dict(), "neighbours": _related_summaries(snapshot, note)}

    return read_note
