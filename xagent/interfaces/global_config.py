"""Global host/gateway configuration stored at ``~/.xagent/config.yaml``.

Keeps machine-level listeners (Web UI + Device Gateway) and reverse-proxy-agnostic
public URLs separate from per-agent ``config.yaml`` files.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

import yaml

from ..core.config import BaseAgentConfig
from .cli.agents import AgentRegistryError, load_agent_registry_or_empty, management_root

GLOBAL_CONFIG_FILENAME = "config.yaml"
DEFAULT_WEB_CLIENT_PORT = 1415
DEFAULT_DEVICE_GATEWAY_PORT = 1416
DEFAULT_TRUSTED_PROXIES: tuple[str, ...] = ("127.0.0.1", "::1")

_ALLOWED_TOP_KEYS = {"web", "device_gateway", "public"}
_ALLOWED_LISTENER_KEYS = {"enabled", "host", "port"}
_ALLOWED_PUBLIC_KEYS = {"web_url", "device_url", "trusted_proxies"}


def global_config_path(*, root: Optional[Path] = None) -> Path:
    """Return the path to the global host configuration file."""
    return (root or management_root()).expanduser().resolve() / GLOBAL_CONFIG_FILENAME


def default_global_config() -> dict[str, Any]:
    """Return a fresh copy of the default global configuration."""
    return {
        "web": {
            "enabled": True,
            "host": BaseAgentConfig.DEFAULT_HOST,
            "port": DEFAULT_WEB_CLIENT_PORT,
        },
        "device_gateway": {
            "enabled": True,
            "host": BaseAgentConfig.DEFAULT_HOST,
            "port": DEFAULT_DEVICE_GATEWAY_PORT,
        },
        "public": {
            "web_url": "",
            "device_url": "",
            "trusted_proxies": list(DEFAULT_TRUSTED_PROXIES),
        },
    }


def _validate_keys(mapping: Mapping[str, Any], section: str, allowed: set[str]) -> None:
    unsupported = sorted(set(mapping) - allowed)
    if unsupported:
        raise ValueError(f"Unsupported {section} key(s): {', '.join(unsupported)}")


def normalize_public_url(value: Any, *, allow_ws: bool = False, field_name: str = "public_url") -> str:
    """Validate and normalize an optional public URL (empty string allowed)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    raw = value.strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    allowed_schemes = {"http", "https", "ws", "wss"} if allow_ws else {"http", "https"}
    if parsed.scheme.lower() not in allowed_schemes:
        schemes_label = "http, https, ws, or wss" if allow_ws else "http or https"
        raise ValueError(f"{field_name} must use {schemes_label}")
    if not parsed.hostname:
        raise ValueError(f"{field_name} must include a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} has an invalid port") from exc
    if port == 0:
        raise ValueError(f"{field_name} has an invalid port")
    if parsed.username or parsed.password:
        raise ValueError(f"{field_name} must not include embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not include a query string or fragment")
    normalized_path = parsed.path.rstrip("/")
    normalized = urlunsplit((parsed.scheme.lower(), parsed.netloc, normalized_path, "", ""))
    return normalized.rstrip("/")


def to_ws_url(url: str) -> str:
    """Convert an http/https/ws/wss URL to its ws/wss equivalent."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme == "https":
        scheme = "wss"
    elif scheme == "http":
        scheme = "ws"
    return urlunsplit((scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, "")).rstrip("/")


def _normalize_listener(raw: Any, *, section: str, defaults: Mapping[str, Any]) -> dict[str, Any]:
    if raw is None:
        return dict(defaults)
    if not isinstance(raw, Mapping):
        raise ValueError(f"{section} must be a dictionary")
    _validate_keys(raw, section, _ALLOWED_LISTENER_KEYS)

    enabled = raw.get("enabled", defaults["enabled"])
    if not isinstance(enabled, bool):
        raise ValueError(f"{section}.enabled must be a boolean")

    host = raw.get("host", defaults["host"])
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"{section}.host must be a non-empty string")

    port = raw.get("port", defaults["port"])
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"{section}.port must be an integer between 1 and 65535")

    return {
        "enabled": enabled,
        "host": host.strip(),
        "port": port,
    }


def _normalize_trusted_proxies(raw: Any) -> list[str]:
    if raw is None:
        return list(DEFAULT_TRUSTED_PROXIES)
    if not isinstance(raw, list):
        raise ValueError("public.trusted_proxies must be a list of strings")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("public.trusted_proxies entries must be non-empty strings")
        token = item.strip()
        if token not in result:
            result.append(token)
    return result


def validate_global_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and return a normalized copy of the global configuration."""
    defaults = default_global_config()
    if config is None:
        return defaults
    if not isinstance(config, Mapping):
        raise ValueError("Global configuration must be a dictionary")

    _validate_keys(config, "global config", _ALLOWED_TOP_KEYS)

    web_cfg = _normalize_listener(config.get("web"), section="web", defaults=defaults["web"])
    device_cfg = _normalize_listener(
        config.get("device_gateway"),
        section="device_gateway",
        defaults=defaults["device_gateway"],
    )

    if (
        web_cfg["enabled"]
        and device_cfg["enabled"]
        and web_cfg["host"] == device_cfg["host"]
        and web_cfg["port"] == device_cfg["port"]
    ):
        raise ValueError(
            f"web and device_gateway cannot listen on the same address ({web_cfg['host']}:{web_cfg['port']})"
        )

    raw_public = config.get("public")
    if raw_public is None:
        public_cfg = deepcopy(defaults["public"])
    else:
        if not isinstance(raw_public, Mapping):
            raise ValueError("public must be a dictionary")
        _validate_keys(raw_public, "public", _ALLOWED_PUBLIC_KEYS)
        public_cfg = {
            "web_url": normalize_public_url(raw_public.get("web_url"), allow_ws=False, field_name="public.web_url"),
            "device_url": normalize_public_url(
                raw_public.get("device_url"), allow_ws=True, field_name="public.device_url"
            ),
            "trusted_proxies": _normalize_trusted_proxies(raw_public.get("trusted_proxies")),
        }

    return {
        "web": web_cfg,
        "device_gateway": device_cfg,
        "public": public_cfg,
    }


def _looks_like_legacy_agent_config(data: Mapping[str, Any]) -> bool:
    """Detect a legacy single-agent config.yaml living directly under ~/.xagent/."""
    return "provider" in data and not ({"device_gateway", "public"} & set(data))


def load_global_config(*, root: Optional[Path] = None, strict: bool = False) -> dict[str, Any]:
    """Load and validate ``~/.xagent/config.yaml``, returning defaults when absent."""
    path = global_config_path(root=root)
    if not path.is_file():
        return default_global_config()
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, Mapping):
        if strict:
            raise ValueError(f"Global configuration must be a mapping: {path}")
        return default_global_config()
    if _looks_like_legacy_agent_config(data):
        if strict:
            raise ValueError(
                f"{path} looks like a per-agent config (contains 'provider'), not a global gateway config."
            )
        return default_global_config()
    return validate_global_config(data)


def save_global_config(config: Mapping[str, Any], *, root: Optional[Path] = None) -> Path:
    """Validate and atomically write ``~/.xagent/config.yaml``."""
    normalized = validate_global_config(config)
    path = global_config_path(root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(normalized, sort_keys=False, allow_unicode=False),
        encoding="utf-8",
    )
    return path


def _loopback_host(host: str) -> str:
    cleaned = str(host or BaseAgentConfig.DEFAULT_HOST).strip() or BaseAgentConfig.DEFAULT_HOST
    if cleaned == "0.0.0.0":
        return "127.0.0.1"
    if cleaned == "::":
        return "::1"
    return cleaned


def _format_host_port(host: str, port: int | str) -> str:
    formatted = _loopback_host(host)
    if ":" in formatted and not formatted.startswith("["):
        formatted = f"[{formatted}]"
    return f"{formatted}:{port}"


def local_api_http_url(agent_config: Mapping[str, Any]) -> str:
    """Return the local loopback HTTP URL for an agent's API channel."""
    channels = agent_config.get("channels") if isinstance(agent_config, Mapping) else None
    api = channels.get("api") if isinstance(channels, Mapping) else None
    api = api if isinstance(api, Mapping) else {}
    host = str(api.get("host") or BaseAgentConfig.DEFAULT_HOST)
    port = api.get("port")
    if port is None:
        port = BaseAgentConfig.DEFAULT_PORT
    return f"http://{_format_host_port(host, port)}"


def local_api_ws_url(agent_config: Mapping[str, Any]) -> str:
    """Return the local loopback WebSocket URL for an agent's API channel."""
    return to_ws_url(local_api_http_url(agent_config))


def resolve_agent_name_for_config_dir(
    config_dir: Path,
    *,
    root: Optional[Path] = None,
) -> Optional[str]:
    """Return the registered agent name whose directory matches ``config_dir``."""
    target = Path(config_dir).expanduser().resolve()
    registry_root = root or management_root()
    try:
        registry = load_agent_registry_or_empty(root=registry_root)
    except (AgentRegistryError, OSError, yaml.YAMLError):
        return None
    for name, entry in registry.agents.items():
        if entry.path.expanduser().resolve() == target:
            return name
    return None


def resolve_device_public_url(
    *,
    agent_config: Mapping[str, Any],
    config_dir: Path,
    agent_name: Optional[str] = None,
    global_config: Optional[Mapping[str, Any]] = None,
    root: Optional[Path] = None,
) -> str:
    """Resolve the device-facing WebSocket base URL for one agent.

    Precedence:
    1. Per-agent override: ``channels.api.public_url``
    2. Global device gateway URL: ``public.device_url`` + ``/a/{agent_name}``
       (applies only to registered agents addressable through the device gateway)
    3. Local loopback fallback: ``ws://{host}:{port}``
    """
    channels = agent_config.get("channels") if isinstance(agent_config, Mapping) else None
    api = channels.get("api") if isinstance(channels, Mapping) else None
    if isinstance(api, Mapping):
        agent_override = str(api.get("public_url") or "").strip()
        if agent_override:
            return to_ws_url(normalize_public_url(agent_override, allow_ws=True, field_name="channels.api.public_url"))

    resolved_agent = agent_name or resolve_agent_name_for_config_dir(config_dir, root=root)
    if resolved_agent:
        cfg = global_config if global_config is not None else load_global_config(root=root)
        public_cfg = cfg.get("public") if isinstance(cfg, Mapping) else None
        device_url = str((public_cfg or {}).get("device_url") or "").strip()
        if device_url:
            base = to_ws_url(normalize_public_url(device_url, allow_ws=True, field_name="public.device_url"))
            return f"{base}/a/{resolved_agent}"

    return local_api_ws_url(agent_config)


def _effective_port(parsed) -> int | None:
    if parsed.port is not None:
        return parsed.port
    if parsed.scheme in {"https", "wss"}:
        return 443
    if parsed.scheme in {"http", "ws"}:
        return 80
    return None


def is_trusted_admin_origin(
    origin: Optional[str],
    *,
    request_hostname: Optional[str],
    client_host: Optional[str] = None,
    forwarded_host: Optional[str] = None,
    global_config: Optional[Mapping[str, Any]] = None,
    root: Optional[Path] = None,
) -> bool:
    """Validate browser Origin against the request host, public.web_url, or a trusted proxy."""
    if not origin:
        return True
    try:
        source = urlsplit(origin)
    except ValueError:
        return False
    if source.scheme not in {"http", "https"} or not source.hostname:
        return False
    if request_hostname and source.hostname == request_hostname:
        return True

    try:
        cfg = global_config if global_config is not None else load_global_config(root=root)
    except Exception:
        cfg = default_global_config()
    public_cfg = cfg.get("public") if isinstance(cfg, Mapping) else None
    public_cfg = public_cfg if isinstance(public_cfg, Mapping) else {}

    web_url = str(public_cfg.get("web_url") or "").strip()
    if web_url:
        try:
            target = urlsplit(web_url)
            if (
                source.scheme == target.scheme
                and source.hostname == target.hostname
                and _effective_port(source) == _effective_port(target)
            ):
                return True
        except ValueError:
            pass

    trusted_proxies = {str(entry).strip() for entry in (public_cfg.get("trusted_proxies") or ())}
    if forwarded_host and client_host and (client_host in trusted_proxies or "*" in trusted_proxies):
        first_host = forwarded_host.split(",", 1)[0].strip()
        if first_host:
            try:
                forwarded = urlsplit(f"{source.scheme}://{first_host}")
                if forwarded.hostname and source.hostname == forwarded.hostname:
                    return True
            except ValueError:
                pass

    return False


__all__ = [
    "DEFAULT_DEVICE_GATEWAY_PORT",
    "DEFAULT_TRUSTED_PROXIES",
    "DEFAULT_WEB_CLIENT_PORT",
    "GLOBAL_CONFIG_FILENAME",
    "default_global_config",
    "global_config_path",
    "is_trusted_admin_origin",
    "load_global_config",
    "local_api_http_url",
    "local_api_ws_url",
    "normalize_public_url",
    "resolve_agent_name_for_config_dir",
    "resolve_device_public_url",
    "save_global_config",
    "to_ws_url",
    "validate_global_config",
]
