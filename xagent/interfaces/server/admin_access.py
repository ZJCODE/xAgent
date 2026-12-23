"""Route live mutations through the owner and lock offline mutations."""
from __future__ import annotations

import httpx
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response

from ...core.runtime.client import RuntimeClient
from ...core.runtime.ownership import RuntimeOwnership, runtime_is_active

ADMIN_PREFIXES = (
    "/api/agent/", "/api/tasks", "/api/memory/", "/api/messages",
    "/api/workspace/", "/api/skills/",
    "/api/devices",
)


def register_admin_access(app: FastAPI, resolve_admin) -> None:
    if getattr(app.state, "admin_access_registered", False):
        return
    app.state.admin_access_registered = True

    @app.middleware("http")
    async def owner_mutations(request: Request, call_next):
        path = request.url.path
        # Preview reads saved settings and synthesizes a fixed clip. It neither
        # mutates Agent state nor needs the runtime owner's write lock.
        if request.method == "POST" and path == "/api/agent/voice/preview":
            return await call_next(request)
        mutation = request.method in {"POST", "PUT", "PATCH", "DELETE"}
        # Channel setup resolves Web-local QR sessions before apply_channel_setup
        # forwards the credentials to the runtime owner or acquires the offline lock.
        admin_path = path.startswith(ADMIN_PREFIXES)
        # The web data view only knows saved permissions. Ask the running owner
        # for its effective settings even when the public API is disabled.
        live_permissions = request.method == "GET" and path == "/api/agent/permissions"
        if not admin_path or not (mutation or live_permissions):
            return await call_next(request)
        server = resolve_admin()
        if getattr(server, "is_runtime_owner", False):
            # Editing memory while an active turn or diary commit uses it is
            # rejected, rather than letting two operations corrupt each other.
            if path.startswith("/api/memory/"):
                if getattr(getattr(server.agent, "inbox", None), "busy", False):
                    return JSONResponse({"detail": "Wait for the current Agent turn before editing memory."}, status_code=409)
                handler = getattr(server.agent, "memory_handler", None)
                if handler is not None:
                    async with handler._maintenance_guard(refresh_state=True):
                        return await call_next(request)
            return await call_next(request)
        root = server.config_dir
        if runtime_is_active(root):
            try:
                upstream = await RuntimeClient(root).request(
                    request.method, path, params=list(request.query_params.multi_items()),
                    content=await request.body(),
                    headers={"content-type": request.headers.get("content-type", "application/json")},
                )
                return Response(upstream.content, status_code=upstream.status_code,
                                media_type=upstream.headers.get("content-type"))
            except httpx.HTTPStatusError as exc:
                return Response(exc.response.content, status_code=exc.response.status_code, media_type="application/json")
            except Exception as exc:
                return JSONResponse({"detail": f"Agent runtime is unavailable: {exc}"}, status_code=503)
        if live_permissions:
            return await call_next(request)
        ownership = RuntimeOwnership(root)
        try:
            ownership.acquire()
        except Exception as exc:
            return JSONResponse({"detail": f"Agent runtime acquired ownership; retry this operation: {exc}"}, status_code=409)
        try:
            return await call_next(request)
        finally:
            ownership.release()
