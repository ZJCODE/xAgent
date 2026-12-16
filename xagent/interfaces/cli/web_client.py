"""Configuration and process paths for the built-in browser web client."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

from ...core.config import BaseAgentConfig
from ..global_config import (
    DEFAULT_DEVICE_GATEWAY_PORT,
    DEFAULT_WEB_CLIENT_PORT,
    load_global_config,
)
from .agents import management_root
from .channels import api_config, load_config_file
from .processes import ManagedProcessPaths


def web_client_config(
    config: Mapping[str, Any],
    *,
    root: Optional[Path] = None,
) -> dict[str, Any]:
    """Return normalized global web client settings merged with API defaults."""
    global_cfg = load_global_config(root=root or web_client_runtime_root())
    global_web = global_cfg["web"]
    global_public = global_cfg["public"]

    web_cfg = config.get("web") if isinstance(config, Mapping) else None
    web_cfg = dict(web_cfg) if isinstance(web_cfg, Mapping) else {}

    api_cfg = api_config(config)
    api_url = str(web_cfg.get("api_url") or "").strip() or _default_api_url(api_cfg)

    return {
        "enabled": bool(global_web.get("enabled", True)) and bool(web_cfg.get("enabled", True)),
        "host": str(global_web.get("host") or BaseAgentConfig.DEFAULT_HOST),
        "port": int(global_web.get("port") or DEFAULT_WEB_CLIENT_PORT),
        "api_url": api_url.rstrip("/"),
        "public_url": str(global_public.get("web_url") or "").strip(),
    }


def device_gateway_config(*, root: Optional[Path] = None) -> dict[str, Any]:
    """Return normalized global device gateway listener and public URL settings."""
    global_cfg = load_global_config(root=root or web_client_runtime_root())
    gateway_cfg = global_cfg["device_gateway"]
    public_cfg = global_cfg["public"]
    return {
        "enabled": bool(gateway_cfg.get("enabled", True)),
        "host": str(gateway_cfg.get("host") or BaseAgentConfig.DEFAULT_HOST),
        "port": int(gateway_cfg.get("port") or DEFAULT_DEVICE_GATEWAY_PORT),
        "public_url": str(public_cfg.get("device_url") or "").strip(),
    }


def _default_api_url(api_cfg: Mapping[str, Any]) -> str:
    host = str(api_cfg.get("host") or BaseAgentConfig.DEFAULT_HOST).strip() or BaseAgentConfig.DEFAULT_HOST
    port = api_cfg.get("port")
    if port is None:
        port = BaseAgentConfig.DEFAULT_PORT
    return f"http://{browser_address(host, port)}"


def browser_address(host: str, port: str | int) -> str:
    host = "127.0.0.1" if host == "0.0.0.0" else host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}"


def configured_api_address(config: Mapping[str, Any]) -> str:
    host = str(config.get("host") or BaseAgentConfig.DEFAULT_HOST).strip() or BaseAgentConfig.DEFAULT_HOST
    port = str(config.get("port") or BaseAgentConfig.DEFAULT_PORT).strip() or str(BaseAgentConfig.DEFAULT_PORT)
    return browser_address(host, port)


def web_client_runtime_root() -> Path:
    """Return the global runtime root for the web client process."""
    return management_root()


def web_client_paths(*, root: Optional[Path] = None) -> ManagedProcessPaths:
    """Return global PID and log paths for the managed web client process."""
    runtime_root = (root or web_client_runtime_root()).expanduser().resolve()
    return ManagedProcessPaths(
        pid_path=runtime_root / "run" / "web.pid",
        log_path=runtime_root / "logs" / "web.log",
    )


def web_client_local_url(config: Mapping[str, Any], *, root: Optional[Path] = None) -> str:
    """Return the local loopback/bind URL for the web client."""
    web_cfg = web_client_config(config, root=root)
    host = str(web_cfg["host"])
    port = int(web_cfg["port"])
    return f"http://{browser_address(host, port)}"


def web_client_public_url(config: Mapping[str, Any], *, root: Optional[Path] = None) -> str:
    """Return the browser-facing URL for the web client (public URL if configured)."""
    web_cfg = web_client_config(config, root=root)
    public_url = str(web_cfg.get("public_url") or "").strip()
    if public_url:
        return public_url
    host = str(web_cfg["host"])
    port = int(web_cfg["port"])
    return f"http://{browser_address(host, port)}"


def device_gateway_local_url(*, root: Optional[Path] = None) -> str:
    """Return the local bind URL for the device gateway."""
    gw_cfg = device_gateway_config(root=root)
    return f"http://{browser_address(str(gw_cfg['host']), int(gw_cfg['port']))}"


def api_url_to_ws_url(api_url: str) -> str:
    parsed = urlparse(api_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return parsed._replace(scheme=scheme).geturl()


__all__ = [
    "DEFAULT_DEVICE_GATEWAY_PORT",
    "DEFAULT_WEB_CLIENT_PORT",
    "api_url_to_ws_url",
    "device_gateway_config",
    "device_gateway_local_url",
    "load_config_file",
    "web_client_config",
    "web_client_local_url",
    "web_client_paths",
    "web_client_public_url",
    "web_client_runtime_root",
]
