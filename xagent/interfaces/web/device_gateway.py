"""Dedicated allowlist-only Device Gateway for multi-agent public exposure.

Listens on its own local port (default ``127.0.0.1:1416``) and forwards ONLY
device-facing routes to each registered agent's local loopback API channel:

* ``WS  /a/{agent}/ws/devices/{device_id}``
* ``WS  /a/{agent}/ws/devices/{device_id}/voice``
* ``PUT /a/{agent}/api/device-media/{device_id}/{attachment_id}``
* ``GET /a/{agent}/api/linux-node`` and ``/a/{agent}/api/linux-node/{arch}``
* ``GET /a/{agent}/api/mac-node`` and ``/a/{agent}/api/mac-node/{arch}``
* ``GET /api/ready``

Admin, chat, workspace, skills, pairing-code generation, and browser-voice
routes are intentionally absent so this listener can be safely exposed on a
dedicated device hostname without interactive login.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

from ..cli.agents import AgentRegistryError, load_agent_registry_or_empty, validate_agent_name
from ..cli.channels import load_config_file
from ..global_config import local_api_http_url, to_ws_url

_ARCH_PATTERN = re.compile(r"^(amd64|arm64)(\.sha256)?$")
_SAFE_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})
_WS_MAX_MESSAGE_BYTES = 2 * 1024 * 1024
_WS_PING_INTERVAL = 10.0
_WS_PING_TIMEOUT = 10.0
_VALID_WS_CLOSE_CODES = frozenset({1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1013})


def _safe_ws_close_code(code: Optional[int]) -> int:
    if code is None:
        return 1000
    if code in _VALID_WS_CLOSE_CODES or (3000 <= code <= 4999):
        return code
    return 1000


def _ws_forward_headers(websocket: WebSocket) -> dict[str, str]:
    headers: dict[str, str] = {}
    auth = websocket.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth
    return headers


def _extract_handshake_status(exc: Exception) -> Optional[int]:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    legacy_status = getattr(exc, "status_code", None)
    if isinstance(legacy_status, int):
        return legacy_status
    return None


async def _close_client_ws(websocket: WebSocket, *, code: int, reason: str = "") -> None:
    if websocket.client_state.name == "DISCONNECTED":
        return
    try:
        await websocket.close(code=_safe_ws_close_code(code), reason=reason[:120])
    except RuntimeError:
        pass


async def _relay_websockets(client_ws: WebSocket, upstream_ws: Any) -> tuple[Optional[int], str]:
    """Bidirectionally relay text and binary WebSocket frames until either side closes."""
    upstream_close: tuple[Optional[int], str] = (None, "")

    async def client_to_upstream() -> None:
        try:
            while True:
                message = await client_ws.receive()
                if message["type"] == "websocket.disconnect":
                    await upstream_ws.close()
                    break
                if message["type"] == "websocket.receive":
                    data = message.get("text")
                    if data is not None:
                        await upstream_ws.send(data)
                    else:
                        await upstream_ws.send(message.get("bytes") or b"")
        except WebSocketDisconnect:
            await upstream_ws.close()

    async def upstream_to_client() -> None:
        nonlocal upstream_close
        try:
            async for message in upstream_ws:
                if isinstance(message, bytes):
                    await client_ws.send_bytes(message)
                else:
                    await client_ws.send_text(message)
            upstream_close = (
                getattr(upstream_ws, "close_code", None),
                str(getattr(upstream_ws, "close_reason", "") or ""),
            )
        except Exception as exc:
            rcvd = getattr(exc, "rcvd", None)
            if rcvd is not None:
                upstream_close = (getattr(rcvd, "code", None), str(getattr(rcvd, "reason", "") or ""))
                return
            if type(exc).__name__ in {"ConnectionClosedOK", "ConnectionClosedError", "ConnectionClosed"}:
                upstream_close = (
                    getattr(exc, "code", None),
                    str(getattr(exc, "reason", "") or ""),
                )
                return
            raise

    tasks = [
        asyncio.create_task(client_to_upstream()),
        asyncio.create_task(upstream_to_client()),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        exc = task.exception()
        if exc and not isinstance(exc, WebSocketDisconnect):
            raise exc
    return upstream_close


async def proxy_websocket_to_upstream(
    websocket: WebSocket,
    target: str,
    *,
    logger: Optional[logging.Logger] = None,
    unavailable_reason: str = "Agent API is unavailable",
    already_accepted: bool = False,
) -> None:
    """Connect to an upstream WebSocket and relay traffic, preserving auth and close codes."""
    log = logger or logging.getLogger(__name__)
    try:
        import websockets
    except ImportError as exc:  # pragma: no cover - dependency guard
        if already_accepted:
            await _close_client_ws(websocket, code=1011, reason="websockets package is required")
        else:
            await websocket.close(code=1011, reason="websockets package is required")
        raise RuntimeError("websockets package is required") from exc

    headers = _ws_forward_headers(websocket)
    connect_kwargs: dict[str, Any] = {
        "proxy": None,
        "ping_interval": _WS_PING_INTERVAL,
        "ping_timeout": _WS_PING_TIMEOUT,
        "max_size": _WS_MAX_MESSAGE_BYTES,
    }
    if headers:
        connect_kwargs["additional_headers"] = headers

    try:
        try:
            upstream_cm = websockets.connect(target, **connect_kwargs)
        except TypeError:
            fallback_kwargs: dict[str, Any] = {}
            if headers:
                fallback_kwargs["extra_headers"] = headers
            upstream_cm = websockets.connect(target, **fallback_kwargs)

        async with upstream_cm as upstream_ws:
            if not already_accepted:
                await websocket.accept()
            close_code, close_reason = await _relay_websockets(websocket, upstream_ws)
            if close_code is not None:
                await _close_client_ws(websocket, code=close_code, reason=close_reason)
    except WebSocketDisconnect:
        log.debug("Client websocket disconnected during proxy relay")
    except Exception as exc:
        status = _extract_handshake_status(exc)
        if status in {401, 403}:
            await _close_client_ws(websocket, code=1008)
            return
        if status is not None and status >= 500:
            if not already_accepted and websocket.client_state.name == "CONNECTING":
                await websocket.accept()
            await _close_client_ws(websocket, code=1013, reason=unavailable_reason)
            return
        if isinstance(exc, (OSError, TimeoutError, asyncio.TimeoutError)):
            if not already_accepted and websocket.client_state.name == "CONNECTING":
                await websocket.accept()
            await _close_client_ws(websocket, code=1013, reason=unavailable_reason)
            return
        log.warning("WebSocket proxy error for %s: %s", target, exc)
        if not already_accepted and websocket.client_state.name == "CONNECTING":
            await websocket.accept()
        await _close_client_ws(websocket, code=1011, reason=str(exc) or "Proxy error")


def _resolve_agent_upstream_http(
    agent_name: str,
    *,
    registry_root: Optional[Path] = None,
) -> Optional[str]:
    try:
        normalized = validate_agent_name(agent_name)
    except AgentRegistryError:
        return None
    registry = load_agent_registry_or_empty(root=registry_root)
    entry = registry.agents.get(normalized)
    if entry is None:
        return None
    try:
        config = load_config_file(entry.path)
    except Exception:
        return None
    return local_api_http_url(config).rstrip("/")


def _validate_safe_segment(value: str, label: str) -> str:
    if not _SAFE_SEGMENT_PATTERN.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value


def create_device_gateway_app(
    *,
    registry_root: Optional[Path] = None,
    resolve_agent_upstream: Optional[Callable[[str], Optional[str]]] = None,
    logger: Optional[logging.Logger] = None,
) -> FastAPI:
    """Create the allowlist-only FastAPI app for device-facing traffic."""
    log = logger or logging.getLogger("DeviceGateway")
    resolver = resolve_agent_upstream or (lambda name: _resolve_agent_upstream_http(name, registry_root=registry_root))

    app = FastAPI(
        title="xAgent Device Gateway",
        description="Allowlist-only multi-agent device transport gateway",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/api/ready", include_in_schema=False)
    async def readiness():
        return {"device_gateway": True, "pid": os.getpid()}

    def _require_upstream(agent: str) -> str:
        upstream = resolver(agent)
        if not upstream:
            raise HTTPException(status_code=404, detail="Unknown agent")
        return upstream.rstrip("/")

    async def _stream_get(target: str) -> Response:
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=5.0),
            trust_env=False,
        )
        try:
            req = client.build_request("GET", target)
            upstream_resp = await client.send(req, stream=True)
        except httpx.HTTPError:
            await client.aclose()
            return JSONResponse({"detail": "Agent device API is unavailable"}, status_code=503)

        response_headers = {
            key: value
            for key, value in upstream_resp.headers.items()
            if key.lower() not in _HOP_BY_HOP_HEADERS
        }

        async def _close_upstream() -> None:
            await upstream_resp.aclose()
            await client.aclose()

        return StreamingResponse(
            upstream_resp.aiter_bytes(),
            status_code=upstream_resp.status_code,
            headers=response_headers,
            media_type=upstream_resp.headers.get("content-type"),
            background=BackgroundTask(_close_upstream),
        )

    @app.get("/a/{agent}/api/linux-node", include_in_schema=False)
    async def linux_node_installer(agent: str):
        upstream = _require_upstream(agent)
        return await _stream_get(f"{upstream}/api/linux-node")

    @app.get("/a/{agent}/api/mac-node", include_in_schema=False)
    async def mac_node_installer(agent: str):
        upstream = _require_upstream(agent)
        return await _stream_get(f"{upstream}/api/mac-node")

    @app.get("/a/{agent}/api/linux-node/{arch}", include_in_schema=False)
    async def linux_node_binary(agent: str, arch: str):
        if not _ARCH_PATTERN.fullmatch(arch):
            raise HTTPException(status_code=404, detail="Node build unavailable")
        upstream = _require_upstream(agent)
        return await _stream_get(f"{upstream}/api/linux-node/{arch}")

    @app.get("/a/{agent}/api/mac-node/{arch}", include_in_schema=False)
    async def mac_node_binary(agent: str, arch: str):
        if not _ARCH_PATTERN.fullmatch(arch):
            raise HTTPException(status_code=404, detail="Node build unavailable")
        upstream = _require_upstream(agent)
        return await _stream_get(f"{upstream}/api/mac-node/{arch}")

    @app.put("/a/{agent}/api/device-media/{device_id}/{attachment_id}", include_in_schema=False)
    async def upload_device_media(request: Request, agent: str, device_id: str, attachment_id: str):
        upstream = _require_upstream(agent)
        _validate_safe_segment(device_id, "device_id")
        _validate_safe_segment(attachment_id, "attachment_id")

        forward_headers: dict[str, str] = {}
        for name in ("authorization", "content-type", "content-length", "content-encoding", "x-content-sha256"):
            value = request.headers.get(name)
            if value is not None:
                forward_headers[name] = value

        target = (
            f"{upstream}/api/device-media/"
            f"{quote(device_id, safe='')}/{quote(attachment_id, safe='')}"
        )
        params = list(request.query_params.multi_items())

        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=5.0, read=70.0, write=70.0, pool=5.0),
                trust_env=False,
            ) as client:
                upstream_resp = await client.put(
                    target,
                    params=params,
                    headers=forward_headers,
                    content=request.stream(),
                )
        except httpx.HTTPError:
            return JSONResponse({"detail": "Agent device API is unavailable"}, status_code=503)

        response_headers = {
            key: value
            for key, value in upstream_resp.headers.items()
            if key.lower() not in _HOP_BY_HOP_HEADERS
        }
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=response_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    @app.websocket("/a/{agent}/ws/devices/{device_id}")
    async def device_control_socket(websocket: WebSocket, agent: str, device_id: str):
        if not _SAFE_SEGMENT_PATTERN.fullmatch(device_id):
            await websocket.close(code=1008)
            return
        upstream = resolver(agent)
        if not upstream:
            await websocket.close(code=1008)
            return
        ws_base = to_ws_url(upstream)
        query = websocket.scope.get("query_string", b"").decode()
        target = f"{ws_base}/ws/devices/{quote(device_id, safe='')}"
        if query:
            target = f"{target}?{query}"
        await proxy_websocket_to_upstream(
            websocket,
            target,
            logger=log,
            unavailable_reason="Device API is unavailable",
        )

    @app.websocket("/a/{agent}/ws/devices/{device_id}/voice")
    async def device_voice_socket(websocket: WebSocket, agent: str, device_id: str):
        if not _SAFE_SEGMENT_PATTERN.fullmatch(device_id):
            await websocket.close(code=1008)
            return
        upstream = resolver(agent)
        if not upstream:
            await websocket.close(code=1008)
            return
        ws_base = to_ws_url(upstream)
        query = websocket.scope.get("query_string", b"").decode()
        target = f"{ws_base}/ws/devices/{quote(device_id, safe='')}/voice"
        if query:
            target = f"{target}?{query}"
        await proxy_websocket_to_upstream(
            websocket,
            target,
            logger=log,
            unavailable_reason="Device voice API is unavailable",
        )

    return app


__all__ = [
    "create_device_gateway_app",
    "proxy_websocket_to_upstream",
]
