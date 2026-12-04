"""Launcher channels handlers."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from copy import deepcopy
from ...base import BaseAgentConfig
from ..channels import CHANNEL_API, CHANNEL_WEIXIN, api_config, channel_readiness, load_config_file, weixin_config
from ..config_editor import ConfigChange, ConfigUpdate, load_config
from ..overview import build_runtime_overview
from ..processes import running_pid
from ..runtime import _launcher_args, handle_chat
from ..setup import SETUP_EXIT_CANCELLED, handle_init_weixin
from ..terminal_ui import MenuOption, ReturnToLauncherHome, TerminalUI
from ..wizards.config_apply import apply_config_update
from .common import (
    _api_channel_url,
    _launcher_config_snapshot,
    _launcher_overview_subtitle,
    _weixin_channel_is_configured,
)


def _channel_runtime_snapshot(config_dir: Path) -> dict[str, Any]:
    from .. import launcher as _lc

    cached = _lc.runtime_snapshot(config_dir)
    if cached.get("state") == "stopped":
        return cached
    # Operations can finish after their final state-file write. Ask the owner
    # for fresh capabilities, including whether retained resources can be cleaned.
    current = asyncio.run(_lc.runtime_status(config_dir))
    return {**current, "state": current.get("status", "stopped")}


def _channel_control_view(config_dir: Path, channel: str, runtime: dict[str, Any]) -> dict[str, Any]:
    """Use owner-published capabilities; saved configuration is only an offline preview."""
    published = runtime.get("channels", {}).get(channel, {})
    row = dict(published) if isinstance(published, dict) else {}
    stopped = runtime.get("state") == "stopped"
    if stopped or "ready" not in row:
        ready, detail = channel_readiness(_launcher_config_snapshot(config_dir), channel, config_dir)
        row.update(ready=ready, config_error=detail)
    if stopped:
        row.update(state="disconnected", error="")
    available = runtime.get("runtime_ready") and runtime.get("state") in {"running", "degraded"}
    row["can_connect"] = bool(available and row["ready"] and row.get("can_connect"))
    row["can_disconnect"] = bool(available and row.get("can_disconnect"))
    state = row.get("state", "unavailable")
    labels = {
        "running": "Connected", "connected": "Connected", "disconnected": "Disconnected",
        "starting": "Connecting", "connecting": "Connecting", "reconnecting": "Reconnecting",
        "disconnecting": "Disconnecting", "failed": "Failed",
    }
    row["label"] = labels.get(state, "Unavailable")
    if state == "disconnected" and not row["ready"]:
        row["label"] = "Needs configuration"
    return row


def _channel_connection_actions(runtime: dict[str, Any], row: dict[str, Any]) -> list[MenuOption]:
    disconnect = row["can_disconnect"] or row.get("state") in {
        "running", "connected", "starting", "connecting", "reconnecting", "disconnecting",
    }
    if runtime.get("state") == "stopped":
        description = "Start the Agent under Runtime first."
    elif not runtime.get("runtime_ready") or runtime.get("state") not in {"running", "degraded"}:
        description = "Wait for the Agent to be ready."
    elif disconnect:
        description = "Disconnecting; please wait." if row.get("state") == "disconnecting" else (
            "Retry cleanup before connecting again." if row.get("state") == "failed"
            else "Disconnect this channel; keep configuration and history."
        )
    elif not row["ready"]:
        description = row.get("config_error") or "Configure this channel before connecting."
    else:
        description = "Connect this channel; restart restores active connections."
    action = "disconnect" if disconnect else "connect"
    return [MenuOption(action, "Disconnect" if disconnect else "Connect", description,
                       disabled=not row[f"can_{action}"])]


def _channel_menu_subtitle(config_dir: Path, runtime: dict[str, Any], row: dict[str, Any]) -> str:
    lines = [f"Runtime: {config_dir}", f"Agent: {runtime.get('state', 'stopped')} • Channel: {row['label']}"]
    if row.get("error") or (not row["ready"] and row.get("config_error")):
        lines.append(str(row.get("error") or row["config_error"]))
    if runtime.get("needs_restart"):
        lines.append("Configuration changed; restart the Agent to apply it.")
    lines.append("Restart restores active connections; Stop then Start uses default connections.")
    return "\n".join(lines)


def _launcher_channel_options(config_dir: Path) -> list[MenuOption]:
    from .. import launcher as _lc

    runtime = _lc._channel_runtime_snapshot(config_dir)
    options = [
        MenuOption(
            key="chat",
            title="Chat",
            description="Talk with the configured agent in the terminal.",
        ),
    ]
    badge_styles = {
        "Connected": ("●", "bold green"),
        "Connecting": ("◌", "yellow"),
        "Reconnecting": ("◌", "yellow"),
        "Disconnecting": ("◌", "yellow"),
        "Failed": ("!", "bold red"),
        "Needs configuration": ("○", "yellow"),
    }
    for channel, title in ((CHANNEL_API, "API"),
                           (CHANNEL_WEIXIN, "Weixin")):
        row = _channel_control_view(config_dir, channel, runtime)
        control = _channel_connection_actions(runtime, row)[0]
        symbol, style = badge_styles.get(row["label"], ("○", "grey50"))
        options.append(MenuOption(channel, title, control.description,
                                  badge=f"{symbol} {row['label']}", badge_style=style))
    options.append(MenuOption(key="back", title="Back", description="Return to the main launcher."))
    return options


def _managed_channel_actions(
    config_dir: Path, channel: str, *, runtime: dict[str, Any] | None = None,
) -> list[MenuOption]:
    from .. import launcher as _lc

    runtime = runtime if runtime is not None else _lc._channel_runtime_snapshot(config_dir)
    row = _channel_control_view(config_dir, channel, runtime)
    actions = _channel_connection_actions(runtime, row)
    channel_ready = True
    if channel == CHANNEL_API:
        actions.append(MenuOption("configure", "Configure", "Set the API address and whether it is enabled."))
        actions.append(MenuOption("address", "Address", "Show the HTTP/WebSocket API address."))
    if channel == CHANNEL_WEIXIN:
        channel_ready = _weixin_channel_is_configured(config_dir)
        actions.append(
            MenuOption(
                "setup",
                "Configure" if channel_ready else "Set up",
                "Replace channels.weixin credentials."
                if channel_ready
                else "Configure channels.weixin before starting this channel.",
            )
        )
    actions.append(MenuOption("refresh", "Refresh", "Refresh the channel state and available actions."))
    actions.append(MenuOption("back", "Back", "Return to Channel. Start the Agent from Runtime."))
    return actions


def _run_managed_channel_action(config_dir: Path, channel: str, action: str) -> int:
    if action in {"connect", "disconnect"}:
        from .. import launcher as _lc

        return _lc.handle_channel_connection(
            _launcher_args(
                config_dir=str(config_dir),
                channel=channel,
                channel_action=action,
            )
        )
    if action == "setup":
        if channel == CHANNEL_WEIXIN:
            already_configured = _weixin_channel_is_configured(config_dir)
            return handle_init_weixin(
                _launcher_args(
                    config_dir=str(config_dir),
                    base_url=None,
                    cdn_base_url=None,
                    bot_type="3",
                    owner_only=True,
                    allow_users=None,
                    media_enabled=True,
                    force=already_configured,
                    show_intro=False,
                    show_next_steps=False,
                )
            )
    if channel == CHANNEL_API and action == "address":
        print(_api_channel_url(config_dir))
        return 0
    print(f"Unknown channel action: {action}")
    return 1


def _weixin_config_subtitle(config_dir: Path) -> str:
    if not _weixin_channel_is_configured(config_dir):
        return "Weixin is not configured yet."
    data = weixin_config(_launcher_config_snapshot(config_dir))
    account_id = str(data.get("account_id") or "").strip()
    return f"Configured account: {account_id}" if account_id else "Weixin is configured."


def _launcher_weixin_setup_args(config_dir: Path):
    return _launcher_args(
        config_dir=str(config_dir),
        base_url=None,
        cdn_base_url=None,
        bot_type="3",
        owner_only=True,
        allow_users=None,
        media_enabled=True,
        force=_weixin_channel_is_configured(config_dir),
        show_intro=False,
        show_next_steps=False,
    )


def _run_weixin_config_launcher(ui: TerminalUI, config_dir: Path) -> None:
    while True:
        option = ui.select_menu(
            title="xAgent Channel / Weixin / Configure",
            subtitle=_weixin_config_subtitle(config_dir),
            options=[
                MenuOption(
                    "setup",
                    "Configure",
                    "Scan WeChat to create or refresh the Weixin DM channel.",
                ),
                MenuOption("back", "Back", "Return to Weixin."),
            ],
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if option is None or option.key == "back":
            return
        ui.clear()
        result = handle_init_weixin(_launcher_weixin_setup_args(config_dir))
        if result == SETUP_EXIT_CANCELLED:
            continue
        if result == 0:
            ui.pause("Press Enter to return to the launcher")
            raise ReturnToLauncherHome()


def _run_api_config_launcher(ui: TerminalUI, config_dir: Path) -> None:
    config = load_config(config_dir)
    current = api_config(config)
    enabled = ui.confirm("Enable the API channel?", default=bool(current.get("enabled", True)))
    if enabled is None:
        return
    host = ui.ask_text("API host", default=str(current.get("host") or BaseAgentConfig.DEFAULT_HOST)).strip()
    port_text = ui.ask_text("API port", default=str(current.get("port") or BaseAgentConfig.DEFAULT_PORT)).strip()
    try:
        port = int(port_text)
        if not host or not 1 <= port <= 65535:
            raise ValueError("Use a host and a port between 1 and 65535.")
        updated = deepcopy(config)
        updated.setdefault("channels", {})["api"] = {**current, "enabled": enabled, "host": host, "port": port}
        changes = tuple(ConfigChange(f"channels.api.{key}", str(current.get(key, "")), str(value))
                        for key, value in (("enabled", enabled), ("host", host), ("port", port))
                        if current.get(key) != value)
        apply_config_update(ui, config_dir, ConfigUpdate(updated, changes), return_home_on_success=True)
    except (ValueError, OSError) as exc:
        ui.print_panel(f"Cannot configure API: {exc}", title="Channel")


def _run_managed_channel_launcher(
    ui: TerminalUI,
    config_dir: Path,
    channel: str,
    *,
    channel_title: str,
) -> None:
    from .. import launcher as _lc

    while True:
        runtime = _lc._channel_runtime_snapshot(config_dir)
        row = _channel_control_view(config_dir, channel, runtime)
        option = ui.select_menu(
            title=f"xAgent Channel / {channel_title}",
            subtitle=_channel_menu_subtitle(config_dir, runtime, row),
            options=_managed_channel_actions(config_dir, channel, runtime=runtime),
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if option is None or option.key == "back":
            ui.clear()
            return
        ui.clear()
        if option.key == "refresh":
            continue
        if option.key == "setup" and channel == CHANNEL_WEIXIN:
            _run_weixin_config_launcher(ui, config_dir)
            continue
        if option.key == "configure" and channel == CHANNEL_API:
            _run_api_config_launcher(ui, config_dir)
            continue
        exit_code = _run_managed_channel_action(config_dir, channel, str(option.key))
        if exit_code == SETUP_EXIT_CANCELLED:
            continue
        if exit_code != 0:
            ui.print_panel(f"Channel action exited with status {exit_code}.", title="Channel")
        ui.pause(f"Press Enter to return to {channel_title}")


def _run_channel_launcher(config_dir: Path) -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()

    try:
        while True:
            channel_option = ui.select_menu(
                title="xAgent Channel",
                subtitle=f"Runtime: {config_dir}\nAPI starts by default; other channels connect on demand.",
                options=_launcher_channel_options(config_dir),
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if channel_option is None or channel_option.key == "back":
                ui.clear()
                return 0

            if channel_option.key == "chat":
                ui.clear()
                exit_code = handle_chat(
                    _launcher_args(
                        message=None,
                        config_dir=str(config_dir),
                        user_id=None,
                        verbose=False,
                        stream=None,
                        events=False,
                        memory=True,
                    )
                )
                if exit_code != 0:
                    ui.print_panel(f"Chat exited with status {exit_code}.", title="Channel")
                ui.pause("Press Enter to return to Channel")
                continue

            channel_title = getattr(channel_option, "title", str(channel_option.key).title())
            ui.clear()
            _run_managed_channel_launcher(
                ui,
                config_dir,
                str(channel_option.key),
                channel_title=channel_title,
            )
    except ReturnToLauncherHome:
        ui.clear()
        return 0

