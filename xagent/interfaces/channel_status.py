"""Shared channel readiness and status assembly for CLI and web UI."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import BaseAgentConfig
from .cli.channels import CHANNEL_API, CHANNEL_WEIXIN, api_config, weixin_config
from .cli.processes import managed_paths, running_pid

CHANNEL_LABELS: dict[str, str] = {
    CHANNEL_API: "API",
    CHANNEL_WEIXIN: "Weixin",
}


@dataclass(frozen=True)
class ChannelReadiness:
    configured: bool
    ready: bool
    detail: str


@dataclass(frozen=True)
class ChannelStatusDTO:
    """Static channel status before live runtime overlays."""

    id: str
    label: str
    status: str
    configured: bool
    ready: bool
    detail: str
    pid: int | None
    pid_path: str
    log_path: str
    can_start: bool
    can_stop: bool
    can_restart: bool
    setup_hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "status": self.status,
            "configured": self.configured,
            "ready": self.ready,
            "pid": self.pid,
            "detail": self.detail,
            "pid_path": self.pid_path,
            "log_path": self.log_path,
            "can_start": self.can_start,
            "can_stop": self.can_stop,
            "can_restart": self.can_restart,
            "setup_hint": self.setup_hint,
        }


def api_service_target(data: dict[str, Any]) -> str:
    host = str(data.get("host") or BaseAgentConfig.DEFAULT_HOST).strip() or BaseAgentConfig.DEFAULT_HOST
    port = str(data.get("port") or BaseAgentConfig.DEFAULT_PORT).strip() or str(BaseAgentConfig.DEFAULT_PORT)
    browse_host = "127.0.0.1" if host == "0.0.0.0" else host
    if ":" in browse_host and not browse_host.startswith("["):
        browse_host = f"[{browse_host}]"
    return f"http://{browse_host}:{port}"


def channel_readiness(config: dict[str, Any], channel: str) -> ChannelReadiness:
    if channel == CHANNEL_API:
        data = api_config(config)
        if data.get("enabled", True) is False:
            return ChannelReadiness(configured=True, ready=False, detail="disabled")
        return ChannelReadiness(configured=True, ready=True, detail=api_service_target(data))

    if channel == CHANNEL_WEIXIN:
        data = weixin_config(config)
        account_id = data.get("account_id")
        configured = bool(account_id)
        detail = f"account {account_id}" if account_id else ""
        return ChannelReadiness(configured=configured, ready=configured, detail=detail)

    return ChannelReadiness(configured=False, ready=False, detail="")


def build_managed_channel_status(
    config_dir: Path,
    config: dict[str, Any],
    channel: str,
) -> ChannelStatusDTO:
    paths = managed_paths(config_dir, "runtime")
    pid = running_pid(paths.pid_path)
    readiness = channel_readiness(config, channel)
    runtime_status = "running" if pid is not None else "stopped"
    if not readiness.ready:
        runtime_status = "disabled" if not readiness.configured else "error"
    detail = readiness.detail
    if pid is not None and readiness.ready:
        detail = f"{detail} pid {pid}".strip()

    return ChannelStatusDTO(
        id=channel,
        label=CHANNEL_LABELS[channel],
        status=runtime_status,
        configured=readiness.configured,
        ready=readiness.ready,
        detail=detail,
        pid=pid,
        pid_path=str(paths.pid_path),
        log_path=str(paths.log_path),
        can_start=readiness.ready and pid is None,
        can_stop=pid is not None,
        can_restart=readiness.ready,
    )