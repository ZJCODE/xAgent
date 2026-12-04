"""Monitoring and admin routes for the HTTP server."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Callable

from fastapi import FastAPI
from starlette.responses import JSONResponse

from .admin_agent_routes import register_admin_agent_routes
from .admin_common import WORKSPACE_SEARCH_TEXT_LIMIT, WORKSPACE_TEXT_READ_LIMIT
from .admin_memory_routes import register_admin_memory_routes
from .admin_message_routes import register_admin_message_routes
from .admin_setup_routes import register_admin_setup_routes
from .admin_skills_routes import register_admin_skills_routes
from .admin_task_routes import register_admin_task_routes
from .admin_workspace_routes import register_admin_workspace_routes

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_routes(
    app: FastAPI,
    resolve_admin: Callable[[], "AdminService"],
    *,
    on_config_written: Callable[[], None] | None = None,
    workspace_text_limit: int = WORKSPACE_TEXT_READ_LIMIT,
    workspace_search_text_limit: int = WORKSPACE_SEARCH_TEXT_LIMIT,
) -> None:
    from .admin_access import register_admin_access

    register_admin_access(app, resolve_admin)
    from .device_admin import register_device_admin_routes

    register_device_admin_routes(app, resolve_admin)

    @app.middleware("http")
    async def task_storage_boundary(request, call_next):
        from ...core.runtime.ownership import RuntimeAlreadyRunning
        from ...core.runtime.task_store import TaskStorageError

        try:
            return await call_next(request)
        except (sqlite3.Error, OSError, TaskStorageError, RuntimeAlreadyRunning) as exc:
            if not request.url.path.startswith("/api/tasks"):
                raise
            return JSONResponse(
                {"detail": f"Task storage is unavailable; scheduling has not been acknowledged: {exc}"},
                status_code=503,
            )

    def _notify_config_written() -> None:
        if on_config_written is not None:
            on_config_written()

    from .voice_settings import register_voice_settings_routes

    register_voice_settings_routes(app, resolve_admin, _notify_config_written)

    register_admin_setup_routes(app, resolve_admin, notify_config_written=_notify_config_written)
    register_admin_task_routes(app, resolve_admin)
    register_admin_agent_routes(app, resolve_admin, notify_config_written=_notify_config_written)
    register_admin_memory_routes(app, resolve_admin)
    register_admin_workspace_routes(
        app,
        resolve_admin,
        workspace_text_limit=workspace_text_limit,
        workspace_search_text_limit=workspace_search_text_limit,
    )
    register_admin_skills_routes(app, resolve_admin)
    register_admin_message_routes(app, resolve_admin)