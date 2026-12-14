"""Runtime channel management routes for the built-in web client."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from ..cli.web_client import configured_api_address
from ..cli.channels import (
    CHANNEL_API,
    CHANNEL_VOICE,
    CHANNEL_WEIXIN,
    api_config,
    load_config_file,
    weixin_config,
)
from ..cli.processes import (
    managed_paths,
    running_pid,
    tail_text,
)
from .qr_sessions import get_qr_session_manager
from .session import WebAgentSession

CHANNEL_LABELS: dict[str, str] = {
    CHANNEL_API: "API",
    "feishu": "Feishu",
    CHANNEL_WEIXIN: "Weixin",
}
MANAGED_CHANNELS: tuple[str, ...] = (CHANNEL_API, CHANNEL_WEIXIN, "feishu")
SETUP_CHANNELS: tuple[str, ...] = (CHANNEL_WEIXIN, "feishu")

class ChannelSetupInput(BaseModel):
    force: bool = False
    selection: dict[str, Any] = Field(default_factory=dict)


def register_channel_routes(
    app: FastAPI,
    session_or_resolver: WebAgentSession | Callable[[], Path],
) -> None:
    if isinstance(session_or_resolver, WebAgentSession):
        session = session_or_resolver

        def resolve_config_dir() -> Path:
            return session.get_current_config_dir()
    else:
        session = None
        resolve_config_dir = session_or_resolver

    async def channels_for(config_dir: Path):
        config = _safe_load_config(config_dir)
        from ..cli.agent_runtime import runtime_status
        runtime = await runtime_status(config_dir)
        rows = [_channel_status(config_dir, config, channel) for channel in MANAGED_CHANNELS]
        states = runtime.get("channels", {})
        for row in rows:
            state = states.get(row["id"], {})
            if isinstance(state, dict) and state:
                raw_status = state.get("status") or state.get("state", "disconnected")
                row["status"] = {"connected": "running", "failed": "error"}.get(raw_status, raw_status)
                row["ready"] = state.get("ready", row["ready"])
                row["detail"] = state.get("error") or state.get("config_error") or row["detail"]
            else:
                row["status"] = "disconnected" if row["ready"] else "disabled" if not row["configured"] else "error"
            available = bool(runtime.get("runtime_ready"))
            row.update(can_start=False, can_stop=False, can_restart=False,
                can_connect=available and bool(state.get("can_connect", False)),
                can_disconnect=available and bool(state.get("can_disconnect", False)))
        return {"config_dir": str(config_dir), "channels": rows, "runtime": runtime}

    @app.get("/api/channels", tags=["Channels"])
    async def list_channels():
        return await channels_for(resolve_config_dir().expanduser().resolve())

    async def channel_action(channel: str, action: str):
        normalized = _normalize_channel(channel)
        config_dir = resolve_config_dir().expanduser().resolve()
        from ...core.runtime.client import RuntimeClient, RuntimeUnavailable
        import httpx
        from ..cli.agent_runtime import runtime_status
        runtime = await runtime_status(config_dir)
        if not runtime.get("runtime_ready"):
            raise HTTPException(409, "Start the Agent before managing connections")
        try:
            client = RuntimeClient(config_dir)
            if action == "connect":
                await client.connect_channel(normalized)
            else:
                await client.disconnect_channel(normalized)
        except httpx.HTTPStatusError as exc:
            try:
                detail = exc.response.json().get("detail", "Channel operation failed")
            except ValueError:
                detail = "Channel operation failed"
            raise HTTPException(exc.response.status_code, detail) from exc
        except RuntimeUnavailable as exc:
            raise HTTPException(503, "Agent runtime is unavailable") from exc
        result = await channels_for(config_dir)
        return {"channel": next(row for row in result["channels"] if row["id"] == normalized), "runtime": result["runtime"]}

    @app.post("/api/channels/{channel}/connect", tags=["Channels"])
    async def connect_channel(channel: str):
        return await channel_action(channel, "connect")

    @app.post("/api/channels/{channel}/disconnect", tags=["Channels"])
    async def disconnect_channel(channel: str):
        return await channel_action(channel, "disconnect")

    if session is not None:
        @app.get("/api/channels/{channel}/setup-schema", tags=["Channels"])
        async def channel_setup_schema(channel: str):
            return session.channel_setup_schema(_normalize_setup_channel(channel))

        @app.post("/api/channels/{channel}/setup", tags=["Channels"])
        async def channel_setup(channel: str, input_data: ChannelSetupInput):
            normalized = _normalize_setup_channel(channel)
            selection = input_data.selection
            qr_session = None
            if normalized == "feishu" and "session_id" in selection:
                qr_session = get_qr_session_manager().get(str(selection["session_id"]))
                if (qr_session is None or qr_session.root != str(resolve_config_dir().resolve())
                        or qr_session.status != "confirmed" or not qr_session.credentials):
                    raise HTTPException(409, "Feishu authorization expired or belongs to another Agent")
                selection = qr_session.credentials
            result = session.apply_channel_setup(
                normalized,
                selection_data=selection,
                force=input_data.force,
            )
            config_dir = resolve_config_dir().expanduser().resolve()
            if qr_session is not None:
                qr_session.credentials = None
            config = _safe_load_config(config_dir)
            return {
                "status": "ok",
                "setup": result,
                "channel": _channel_status(config_dir, config, normalized),
            }

        @app.post("/api/channels/{channel}/qr/start", tags=["Channels"])
        async def start_channel_qr(channel: str):
            normalized = _normalize_setup_channel(channel)
            if normalized == "feishu":
                root = resolve_config_dir().resolve()
                return get_qr_session_manager().start_feishu(root, session.current_agent_name or root.name).to_dict()
            if normalized != CHANNEL_WEIXIN:
                raise HTTPException(status_code=400, detail=f"{normalized} does not use QR setup")
            manager = get_qr_session_manager()
            qr_session = manager.start_weixin()
            return qr_session.to_dict()

        @app.get("/api/channels/{channel}/qr/{session_id}", tags=["Channels"])
        async def poll_channel_qr(channel: str, session_id: str):
            normalized = _normalize_setup_channel(channel)
            manager = get_qr_session_manager()
            qr_session = manager.get(session_id)
            if (qr_session is None or qr_session.channel != normalized
                    or (qr_session.root and qr_session.root != str(resolve_config_dir().resolve()))):
                raise HTTPException(status_code=404, detail="QR session not found")
            return qr_session.to_dict()

        @app.delete("/api/channels/{channel}/qr/{session_id}", tags=["Channels"])
        async def cancel_channel_qr(channel: str, session_id: str):
            normalized = _normalize_setup_channel(channel)
            manager = get_qr_session_manager()
            qr_session = manager.get(session_id)
            if (qr_session is None or qr_session.channel != normalized
                    or (qr_session.root and qr_session.root != str(resolve_config_dir().resolve()))):
                raise HTTPException(status_code=404, detail="QR session not found")
            manager.cancel(session_id)
            return {"status": "ok", "session_id": session_id}

    @app.get("/api/runtime", tags=["Runtime"])
    async def get_runtime():
        from ..cli.agent_runtime import runtime_status
        return await runtime_status(resolve_config_dir())

    @app.post("/api/runtime/start", tags=["Runtime"])
    async def start_agent():
        from ..cli.agent_runtime import start_runtime
        try:
            return await asyncio.to_thread(start_runtime, resolve_config_dir())
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/runtime/stop", tags=["Runtime"])
    async def stop_agent():
        from ..cli.agent_runtime import stop_runtime
        try:
            return await stop_runtime(resolve_config_dir())
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/runtime/restart", tags=["Runtime"])
    async def restart_agent():
        from ..cli.agent_runtime import restart_runtime
        config_dir = resolve_config_dir().expanduser().resolve()
        try:
            return await restart_runtime(config_dir)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/runtime/logs", tags=["Runtime"])
    async def runtime_logs(lines: int = Query(80, ge=1, le=1000)):
        from ...core.runtime.ownership import runtime_paths
        path = runtime_paths(resolve_config_dir()).log_path
        text = await asyncio.to_thread(tail_text, path, max_lines=lines)
        return {"log_path": str(path), "text": text, "lines": lines}

    @app.get("/api/channels/{channel}/logs", tags=["Channels"])
    async def channel_logs(channel: str, lines: int = Query(80, ge=1, le=1000)):
        _normalize_channel(channel)
        return {"channel": channel, **await runtime_logs(lines)}


def _normalize_channel(channel: str) -> str:
    normalized = str(channel or "").strip().lower()
    if normalized == CHANNEL_VOICE:
        raise HTTPException(410, "Host voice has been removed. Use the Voice page or a paired WebSocket voice device.")
    if normalized not in MANAGED_CHANNELS:
        raise HTTPException(status_code=404, detail=f"Unknown channel: {channel}")
    return normalized


def _normalize_setup_channel(channel: str) -> str:
    normalized = str(channel or "").strip().lower()
    if normalized == CHANNEL_VOICE:
        raise HTTPException(410, "Configure voice in Agent preferences or with xagent voice setup.")
    if normalized not in SETUP_CHANNELS:
        raise HTTPException(status_code=404, detail=f"Unknown channel: {channel}")
    return normalized


def _safe_load_config(config_dir: Path) -> dict[str, Any]:
    try:
        return load_config_file(config_dir)
    except Exception:
        return {}


def _channel_status(config_dir: Path, config: dict[str, Any], channel: str) -> dict[str, Any]:
    paths = managed_paths(config_dir, "runtime")
    pid = running_pid(paths.pid_path)
    configured, ready, detail, _ = _readiness(config, channel)
    if channel == "feishu":
        from ..cli.channels import channel_readiness, feishu_config
        configured = bool(feishu_config(config).get("app_id"))
        ready, detail = channel_readiness(config, channel, config_dir)
    runtime_status = "running" if pid is not None else "stopped"
    if not ready:
        runtime_status = "disabled" if not configured else "error"
    if pid is not None and ready:
        detail = f"{detail} pid {pid}".strip()

    return {
        "id": channel,
        "label": CHANNEL_LABELS[channel],
        "status": runtime_status,
        "configured": configured,
        "ready": ready,
        "pid": pid,
        "detail": detail,
        "pid_path": str(paths.pid_path),
        "log_path": str(paths.log_path),
        "can_start": ready and pid is None,
        "can_stop": pid is not None,
        "can_restart": ready,
        "setup_hint": "",
    }


def _readiness(config: dict[str, Any], channel: str) -> tuple[bool, bool, str, str]:
    if channel == CHANNEL_API:
        data = api_config(config)
        detail = f"http://{configured_api_address(data)}"
        return True, True, detail, ""

    if channel == CHANNEL_WEIXIN:
        data = weixin_config(config)
        configured = bool(data.get("account_id"))
        detail = f"account {data.get('account_id')}" if data.get("account_id") else ""
        return configured, configured, detail, ""

    return False, False, "", ""
