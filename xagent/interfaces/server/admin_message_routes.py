"""Admin routes for message history."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Callable, Dict, List, Optional

from fastapi import FastAPI, Query

from .serializers import message_item, message_search_result

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_message_routes(app: FastAPI, resolve_admin: Callable[[], "AdminService"]) -> None:

    @app.get("/api/messages", tags=["Monitoring"])
    async def get_messages(
        count: int = Query(50, ge=1, le=500, description="Number of messages to retrieve"),
        offset: int = Query(0, ge=0, description="Number of recent messages to skip"),
    ):
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        messages = await server.message_storage.get_messages(count=count, offset=offset)
        items = [message_item(msg) for msg in messages]
        items.reverse()
        return {
            "messages": items,
            "total": total,
            "count": count,
            "offset": offset,
            "has_more": offset + count < total,
        }

    @app.get("/api/messages/pushes", tags=["Monitoring"])
    async def get_pushes(user_id: str, after: Optional[int] = Query(None, ge=0)):
        storage = resolve_admin().message_storage
        latest = await storage.get_latest_message_cursor()
        if after is None or after >= latest:
            return {"messages": [], "cursor": latest, "has_more": False}
        end = min(after + 500, latest)
        rows = await storage.get_messages_in_cursor_range(after, end)
        items = [message_item(m) for m in rows if m.channel == "api" and m.recipient_id == user_id
                 and m.role.value == "assistant" and m.type.value == "message"
                 and ((m.metadata or {}).get("subconscious") or (m.metadata or {}).get("scheduled_run_id"))]
        return {"messages": items, "cursor": end, "has_more": end < latest}

    @app.get("/api/messages/search", tags=["Monitoring"])
    async def search_messages(
        query: str = Query(..., min_length=1, description="Search text for message content and metadata"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        if total <= 0 or not hasattr(server.message_storage, "get_messages"):
            return {"query": query, "results": []}

        messages = await server.message_storage.get_messages(count=total, offset=0)
        results: List[Dict[str, Any]] = []
        for message in reversed(messages):
            match = message_search_result(message, query)
            if match is None:
                continue
            results.append(match)
            if len(results) >= limit:
                break

        return {"query": query, "results": results}

    @app.get("/api/messages/stats", tags=["Monitoring"])
    async def messages_stats():
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        storage_info = server.message_storage.get_stream_info() if hasattr(server.message_storage, "get_stream_info") else {}
        result: Dict[str, Any] = {"total": total, "storage": storage_info}
        if total > 0:
            oldest_task = server.message_storage.get_messages(count=1, offset=total - 1)
            newest_task = server.message_storage.get_messages(count=1, offset=0)
            oldest, newest = await asyncio.gather(oldest_task, newest_task)
            if oldest:
                result["earliest_timestamp"] = oldest[0].timestamp
            if newest:
                result["latest_timestamp"] = newest[0].timestamp
        return result


def _content_addressed_upload_name(filename: str, content: bytes) -> str:
    safe_name = safe_attachment_filename(filename)
    path = Path(safe_name)
    digest = hashlib.sha1(content).hexdigest()[:12]
    stem = path.stem or "upload"
    return f"{stem}-{digest}{path.suffix}"
