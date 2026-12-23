"""Two read-only model actions over the same turn-scoped memory access layer."""
from __future__ import annotations

from typing import Literal, Optional

from ..core.memory_access import MemoryAccess
from ..utils.tool_decorator import function_tool


def _validate(limit, cursor):
    if type(limit) is not int or limit < 1 or type(cursor) is not int or cursor < 0:
        raise ValueError("Use a positive limit and a nonnegative cursor.")
    return min(limit, 20)


def _error(message):
    return {"status": "unavailable", "results": [], "next_cursor": None, "message": message}


def create_search_memory_tool(memory, is_enabled=True, message_storage=None, note_store=None):
    access = memory if isinstance(memory, MemoryAccess) else MemoryAccess(memory, message_storage, note_store)

    @function_tool(
        name="search_memory", retry_safety="read_only",
        description="Search messages, diaries, notes and relationship profiles.",
        param_descriptions={
            "query": 'JSON array of up to 32 double-quoted strings, e.g. ["Alice", "project X"]. Match any term literally.',
            "limit": "1–20 results. Default 5.",
            "person": "Name or ID for messages and profiles.",
            "date": "Local YYYY, YYYY-MM, YYYY-MM-DD or inclusive 'start to end'.",
            "cursor": "Pagination offset from next_cursor.",
        },
    )
    async def search_memory(
        query: Optional[list[str]] = None,
        source: Literal["all", "messages", "diary", "notes", "relationships"] = "all",
        person: Optional[str] = None, date: Optional[str] = None, limit: int = 5, cursor: int = 0,
    ) -> dict:
        if not is_enabled:
            return _error("Memory disabled.")
        if query is not None and (not isinstance(query, list) or len(query) > 32 or any(
                not isinstance(q, str) or len(q) > 256 for q in query)):
            return _error("Use up to 32 short search terms.")
        if not isinstance(source, str) or not all(v is None or isinstance(v, str) for v in (person, date)):
            return _error("Invalid source, person or date.")
        try:
            size = _validate(limit, cursor)
            turn = await access.for_turn()
            return await turn.search(query, source, (person or "").strip(), date, size, cursor)
        except (ValueError, PermissionError, OverflowError) as exc:
            return _error(str(exc))

    return search_memory


def create_read_memory_tool(access: MemoryAccess):
    @function_tool(
        name="read_memory", retry_safety="read_only",
        description="Read a memory by reference or a diary by date.",
        param_descriptions={
            "ref": (
                "Exact ref, notes:title:TITLE or diary:PERIOD "
                "(recent, YYYY, YYYY-MM, YYYY-Www, YYYY-MM-DD or start to end)."
            ),
            "limit": "1–20 entries. Default 7.",
            "cursor": "Pagination offset from next_cursor.",
        },
    )
    async def read_memory(ref: str, limit: int = 7, cursor: int = 0) -> dict:
        if not isinstance(ref, str) or not ref or len(ref) > 512:
            return _error("Expected a memory ref.")
        try:
            size = _validate(limit, cursor)
            turn = await access.for_turn()
            return await turn.read(ref.strip(), size, cursor)
        except (ValueError, PermissionError, OverflowError) as exc:
            return _error(str(exc))

    return read_memory
