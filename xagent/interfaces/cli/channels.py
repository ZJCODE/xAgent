"""Channel names and normalization for the xAgent CLI."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

import yaml


CHANNEL_API = "api"
CHANNEL_WEIXIN = "weixin"
CHANNEL_FEISHU = "feishu"
CHANNEL_VOICE = "voice"
VALID_CHANNELS = {CHANNEL_API, CHANNEL_WEIXIN, CHANNEL_FEISHU}


def _weixin_channel_enabled(config: Mapping[str, Any]) -> bool:
    if "enabled" in config:
        return bool(config.get("enabled"))
    return bool(config.get("account_id"))


class ChannelSelectionError(ValueError):
    """Raised when a user provided an invalid channel selection."""


def load_config_file(config_dir: Path) -> dict[str, Any]:
    """Load config.yaml if present; return an empty dict when absent."""
    path = config_dir / "config.yaml"
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ChannelSelectionError(f"Configuration must be a mapping: {path}")
    return data


def default_runtime_channels(config: Mapping[str, Any]) -> list[str]:
    """External channels are opt-in for each runtime session."""
    return [] if api_config(config).get("enabled", True) is False else [CHANNEL_API]


def restart_channels_from_status(status: Mapping[str, Any]) -> list[str] | None:
    """Extract connection intent from a live snapshot, never cached status."""
    channels = status.get("channels")
    if not isinstance(channels, Mapping):
        return None
    selected = []
    for name in (CHANNEL_API, CHANNEL_WEIXIN, CHANNEL_FEISHU):
        if name not in channels:
            continue
        row = channels[name]
        if not isinstance(row, Mapping):
            return None
        if (row.get("state") or row.get("status")) in {"connected", "connecting", "reconnecting", "running"}:
            selected.append(name)
    return selected


def channel_readiness(config: Mapping[str, Any], channel: str, root: Path) -> tuple[bool, str]:
    """Validate the running configuration without opening devices or networks."""
    try:
        if channel == CHANNEL_API:
            data = api_config(config)
            if not str(data.get("host", "127.0.0.1")).strip():
                raise ValueError("Configure an API host")
            if not 0 < int(data.get("port", 8010)) < 65536:
                raise ValueError("Configure a valid API port")
        elif channel == CHANNEL_FEISHU:
            from ...integrations.feishu.binding import secret_path
            app_id = feishu_config(config).get("app_id")
            path = secret_path(root, app_id)
            if not path.is_file() or not path.stat().st_size:
                raise ValueError("Missing Feishu application secret")
        elif channel == CHANNEL_WEIXIN:
            from ...integrations.weixin.config import WeixinAdapterConfig
            from ...integrations.weixin.state import WeixinStateStore
            cfg = WeixinAdapterConfig.from_dict(weixin_config(config))
            if WeixinStateStore(root, create=False).load_credentials(cfg.account_id) is None:
                raise ValueError("Weixin credentials are missing; run setup")
        else:
            return False, "Unknown channel"
    except (ValueError, TypeError, OSError, ImportError):
        # Configuration can contain secrets; never echo validation input.
        return False, f"Configure {channel} before connecting"
    return True, ""


def enabled_channels_from_config(config: Optional[Mapping[str, Any]]) -> list[str]:
    """Return public managed channels enabled by config."""
    channels = config.get("channels") if isinstance(config, Mapping) else None
    if not isinstance(channels, Mapping):
        return [CHANNEL_API]

    api_cfg = channels.get(CHANNEL_API)
    api_enabled = isinstance(api_cfg, Mapping) and bool(api_cfg.get("enabled", True))

    result: list[str] = []
    if api_enabled:
        result.append(CHANNEL_API)

    weixin_cfg = channels.get(CHANNEL_WEIXIN)
    weixin_cfg = weixin_cfg if isinstance(weixin_cfg, Mapping) else {}
    if _weixin_channel_enabled(weixin_cfg):
        result.append(CHANNEL_WEIXIN)

    if feishu_config(config).get("app_id"):
        result.append(CHANNEL_FEISHU)

    return result


def normalize_channel_values(
    values: Optional[Sequence[str]],
    *,
    default: str,
) -> list[str]:
    """Normalize comma-separated/repeated channel values into public channels."""
    raw_values: Iterable[str] = values if values else (default,)
    selected: list[str] = []
    for raw_value in raw_values:
        for token in str(raw_value).split(","):
            channel = token.strip().lower()
            if not channel:
                continue
            if channel == CHANNEL_VOICE:
                raise ChannelSelectionError("Host voice has been removed. Use the Voice page or a paired WebSocket voice device.")
            if channel not in VALID_CHANNELS:
                valid = ", ".join(sorted(VALID_CHANNELS))
                raise ChannelSelectionError(f"Unknown channel {channel!r}. Expected one of: {valid}.")
            if channel not in selected:
                selected.append(channel)

    if not selected:
        raise ChannelSelectionError(
            "No enabled channels found. Configure channels.api, channels.weixin, "
            "or pass --channel explicitly."
        )
    return selected


def api_config(config: Mapping[str, Any]) -> dict[str, Any]:
    channels = config.get("channels") if isinstance(config, Mapping) else None
    if not isinstance(channels, Mapping):
        return {}
    data = channels.get(CHANNEL_API)
    return dict(data) if isinstance(data, Mapping) else {}


def weixin_config(config: Mapping[str, Any]) -> dict[str, Any]:
    channels = config.get("channels") if isinstance(config, Mapping) else None
    if not isinstance(channels, Mapping):
        return {}
    data = channels.get(CHANNEL_WEIXIN)
    if not isinstance(data, Mapping):
        return {}

    runtime_config = dict(data)
    runtime_config.pop("enabled", None)
    return runtime_config


def feishu_config(config: Mapping[str, Any]) -> dict[str, Any]:
    channels = config.get("channels")
    data = channels.get(CHANNEL_FEISHU) if isinstance(channels, Mapping) else None
    return dict(data) if isinstance(data, Mapping) else {}


def voice_config(config: Mapping[str, Any]) -> dict[str, Any]:
    channels = config.get("channels") if isinstance(config, Mapping) else None
    if not isinstance(channels, Mapping):
        return {}
    data = channels.get(CHANNEL_VOICE)
    return dict(data) if isinstance(data, Mapping) else {}
