"""Reverse proxy from the web client to the currently selected agent's api channel."""

from __future__ import annotations

import asyncio
import logging
import json
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urljoin

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse, Response

from ...integrations.api.chat_service import PublicHTTPException, collect_chat_response
from ...integrations.api.input_normalization import chat_arguments, turn_arguments
from ..cli.web_client import api_url_to_ws_url
from .device_gateway import proxy_websocket_to_upstream

_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def register_api_proxy(
    app: FastAPI,
    *,
    resolve_api_url: Callable[[], str],
    resolve_local_api_url: Callable[[], str] | None = None,
    resolve_runtime_root: Callable[[], Path | None] | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Forward chat/observe/health/voice traffic to whichever agent is currently selected.

    ``/api/*`` routes are intentionally NOT proxied here — they
    are served locally by the admin routes mounted directly on the web client,
    so those tabs work without any api channel running. Only the routes that
    require a live model/tool-executing agent are forwarded: chat, observe,
    chat stop, the scheduled-task/subconscious push socket, browser voice
    sockets (``/ws/voice/{session_id}``), and health checks.
    Device sockets (``/ws/devices/*``) are served separately by the Device Gateway.
    """
    logger = logger or logging.getLogger(__name__)

    def _make_root_proxy(route_path: str):
        async def handler(request: Request):
            root = resolve_runtime_root() if resolve_runtime_root is not None else None
            if root is not None:
                return await _local_http_request(request, route_path, root)
            upstream = resolve_api_url().rstrip("/")
            return await _proxy_http_request(request, f"{upstream}{route_path}")

        return handler

    for route_path in ("/chat", "/chat/stop", "/observe"):
        app.add_api_route(
            route_path,
            _make_root_proxy(route_path),
            methods=["POST", "OPTIONS"],
            include_in_schema=False,
        )
    for route_path in ("/health", "/i/health"):
        app.add_api_route(
            route_path,
            _make_root_proxy(route_path),
            methods=["GET", "HEAD", "OPTIONS"],
            include_in_schema=False,
        )

    def _voice_session_id(ws_path: str) -> str | None:
        parts = ws_path.split("/")
        if len(parts) == 2 and parts[0] == "voice" and parts[1] and parts[1] not in {".", ".."}:
            return parts[1]
        return None

    @app.websocket("/ws/{path:path}")
    async def proxy_websocket(websocket: WebSocket, path: str):
        query = websocket.scope.get("query_string", b"").decode()
        voice_session_id = _voice_session_id(path)
        root = resolve_runtime_root() if resolve_runtime_root is not None else None

        if voice_session_id is not None:
            upstream = (
                resolve_local_api_url().rstrip("/")
                if root is not None and resolve_local_api_url is not None
                else resolve_api_url().rstrip("/")
            )
            ws_upstream = api_url_to_ws_url(upstream).rstrip("/")
            target = f"{ws_upstream}/ws/voice/{quote(voice_session_id, safe='')}"
            if query:
                target = f"{target}?{query}"
            await proxy_websocket_to_upstream(
                websocket,
                target,
                logger=logger,
                unavailable_reason="Device voice API is unavailable",
            )
            return

        if root is not None:
            await websocket.accept()
            await _local_websocket(websocket, path, root, logger)
            return

        if path not in {"chat", "observe", "tasks"}:
            await websocket.close(code=1008, reason="Unknown runtime stream")
            return

        upstream = resolve_api_url().rstrip("/")
        ws_upstream = api_url_to_ws_url(upstream)
        target = urljoin(f"{ws_upstream}/", f"ws/{path}")
        if query:
            target = f"{target}?{query}"
        await proxy_websocket_to_upstream(
            websocket,
            target,
            logger=logger,
            unavailable_reason="Agent runtime unavailable",
        )

    logger.info("Proxying chat/observe/voice traffic to the currently selected agent's api channel")


def _chat_kwargs(payload: dict) -> dict:
    from ..server.models import AgentInput
    data = AgentInput.model_validate(payload)
    # This path belongs to the local operator UI. Public ChatInput cannot
    # supply metadata or grant itself a trusted speaker identity.
    return {**chat_arguments(data), **turn_arguments(data),
            "extra_message_metadata": {"identity_verified": True}}



async def _local_http_request(request: Request, path: str, root: Path) -> Response:
    from ...core.runtime.client import RuntimeClient
    from ..cli.agent_runtime import ensure_runtime
    try:
        client = RuntimeClient(root)
        if path in {"/health", "/i/health"}:
            status = await client.status()
            return JSONResponse({**status, "status": status.get("status") or status.get("state", "unknown"),
                                 "service": "xAgent Runtime"})
        payload = await request.json()
        if path == "/chat/stop":
            if not payload.get("turn_id"):
                return JSONResponse({"detail": "turn_id is required"}, status_code=422)
            return JSONResponse(await client.abort(turn_id=payload["turn_id"], channel="api"))
        client = await ensure_runtime(root)
        if path == "/observe":
            return JSONResponse(await client.observe(**payload))
        return JSONResponse(await collect_chat_response(client.chat_events(**_chat_kwargs(payload))))
    except PublicHTTPException as exc:
        return JSONResponse(exc.payload, status_code=exc.status_code)
    except httpx.HTTPStatusError as exc:
        return Response(exc.response.content, status_code=exc.response.status_code, media_type="application/json")
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except Exception as exc:
        return JSONResponse({"detail": str(exc)}, status_code=503)


async def _local_websocket(websocket: WebSocket, path: str, root: Path, logger) -> None:
    from ..cli.agent_runtime import ensure_runtime
    from ...core.runtime.client import RuntimeClient
    from ...core.runtime.ownership import runtime_is_active
    try:
        if path == "tasks":
            # Passive subscriptions must keep offline browsing model-free.
            if not runtime_is_active(root):
                await websocket.close(code=1013, reason="Agent is offline")
                return
            client = RuntimeClient(root)
            user_id = websocket.query_params.get("user_id") or "web_user"
            params = {"user_id": user_id}
            if websocket.query_params.get("resume") == "1":
                params["resume"] = "1"
            async def notifications():
                async with client._client(timeout=None) as transport:
                    async with transport.stream("GET", "/runtime/events", params=params) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if line.strip():
                                event = json.loads(line)
                                if event.get("type") != "keepalive":
                                    await websocket.send_json(event)
            async def disconnected():
                while True:
                    if (await websocket.receive())["type"] == "websocket.disconnect":
                        return
            reader = asyncio.create_task(notifications())
            observer = asyncio.create_task(disconnected())
            try:
                done, _ = await asyncio.wait({reader, observer}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
            finally:
                reader.cancel()
                observer.cancel()
                await asyncio.gather(reader, observer, return_exceptions=True)
            return
        if path not in {"chat", "observe"}:
            await websocket.close(code=1008, reason="Unknown runtime stream")
            return
        client = await ensure_runtime(root)
        if path == "chat":
            from ...integrations.api.chat_relay import parse_chat_frame, relay_chat_socket, steer_text

            async def steer_payload(turn_id: str, payload: dict) -> bool | dict:
                data = parse_chat_frame(payload)
                text = steer_text(data)
                if not text and not data.event_id:
                    return False
                result = await client.steer(
                    turn_id=turn_id,
                    content=text,
                    channel="api",
                    user_id=data.user_id,
                    event_id=data.event_id,
                    request_id=data.request_id,
                )
                return result.get("event") or bool(result.get("steered"))

            await relay_chat_socket(
                websocket,
                lambda payload: client.chat_events(**_chat_kwargs(payload)),
                steer_payload,
            )
            return
        while True:
            payload = await websocket.receive_json()
            try:
                await websocket.send_json({"type": "result", "result": await client.observe(**payload)})
                await websocket.send_json({"type": "done"})
            except ValueError as exc:
                await websocket.send_json({"type": "error", "error": str(exc), "status_code": 422})
                await websocket.send_json({"type": "done"})
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.warning("Local Agent stream failed: %s", exc)
        if websocket.client_state.name == "CONNECTED":
            await websocket.close(code=1011, reason="Agent runtime unavailable")


async def _proxy_http_request(request: Request, target: str) -> Response:
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS and key.lower() != "host"
    }
    body = await request.body()
    params = list(request.query_params.multi_items())

    async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(300.0), trust_env=False) as client:
        upstream_response = await client.request(
            request.method,
            target,
            headers=headers,
            params=params,
            content=body,
        )

    response_headers = {
        key: value
        for key, value in upstream_response.headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS
    }
    return Response(
        content=upstream_response.content,
        status_code=upstream_response.status_code,
        headers=response_headers,
        media_type=upstream_response.headers.get("content-type"),
    )
