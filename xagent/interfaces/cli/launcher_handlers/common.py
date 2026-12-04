"""Launcher common handlers."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from ...base import BaseAgentConfig
from ..agents import AgentRegistryError, load_agent_registry, management_root
from ..channels import api_config, load_config_file, voice_config, weixin_config
from ..overview import RuntimeOverview, STATUS_DISABLED
from ..launcher_menus import (
    MAIN_LAUNCHER_ROWS,
    SETUP_MENU_ROW,
    SETUP_MENU_ROW_INITIAL,
    menu_options,
)
from ..setup import _format_init_command
from ..terminal_ui import MenuOption
from rich.text import Text


def _launcher_config_snapshot(config_dir: Path) -> dict[str, Any]:
    try:
        return load_config_file(config_dir)
    except Exception:
        return {}


def _weixin_channel_is_configured(config_dir: Path) -> bool:
    config = _launcher_config_snapshot(config_dir)
    data = weixin_config(config)
    return bool(data.get("account_id"))


def _api_channel_url(config_dir: Path) -> str:
    config = _launcher_config_snapshot(config_dir)
    data = api_config(config)
    host = str(data.get("host") or BaseAgentConfig.DEFAULT_HOST).strip() or BaseAgentConfig.DEFAULT_HOST
    port = str(data.get("port") or BaseAgentConfig.DEFAULT_PORT).strip() or str(BaseAgentConfig.DEFAULT_PORT)
    browse_host = "127.0.0.1" if host == "0.0.0.0" else host
    if ":" in browse_host and not browse_host.startswith("["):
        browse_host = f"[{browse_host}]"
    return f"http://{browse_host}:{port}"


def _voice_is_configured(config: dict[str, Any]) -> bool:
    data = voice_config(config)
    return bool(data)


def _active_agent_context() -> tuple[str, Path, bool]:
    try:
        registry = load_agent_registry()
        entry = registry.agents[registry.active_agent]
        return entry.name, entry.path, True
    except AgentRegistryError:
        return "", management_root(), False


def _launcher_overview_subtitle(overview: RuntimeOverview) -> str:
    lines = [f"Runtime: {overview.config_dir}"]
    visible_items = [item for item in overview.items if item.name not in {"Config", "Identity", "Data"}]
    active_items = [item for item in visible_items if item.status != STATUS_DISABLED]
    disabled_names = [item.name for item in visible_items if item.status == STATUS_DISABLED]
    if active_items:
        lines.append("")
    for item in active_items:
        line = f"{item.name:<10} {item.value}"
        if item.name in {"API", "Web", "Voice", "Weixin"} and item.value == "running" and item.detail:
            line += f"  {item.detail}"
        elif item.name in {"Runtime", "Tasks"} and item.detail:
            line += f"  {item.detail}"
        lines.append(line)
    if disabled_names:
        lines.append("")
        lines.append(f"Not configured: {', '.join(disabled_names)}")
    return "\n".join(lines)


def _launcher_help_content(*, config_dir: Path, initialized: bool) -> Text:
    setup_command = "xagent setup --force" if initialized else "xagent setup"
    content = Text()
    content.append(f"Runtime: {config_dir}\n\n")

    content.append("Setup:\n")
    content.append("  ")
    content.append(_format_init_command(setup_command, config_dir=config_dir), style="cyan")
    content.append("\n    Configure the active agent.\n")
    content.append("  ")
    content.append(_format_init_command("xagent agents list", config_dir=config_dir), style="cyan")
    content.append("\n    List agents; use ")
    content.append(_format_init_command("xagent agents select <name>", config_dir=config_dir), style="cyan")
    content.append(" to switch.\n")

    content.append("\nUse Now:\n")
    content.append("  ")
    content.append(_format_init_command("xagent chat", config_dir=config_dir), style="cyan")
    content.append("\n    Chat in the terminal; use ")
    content.append(_format_init_command('xagent chat "Hey"', config_dir=config_dir), style="cyan")
    content.append(" for one message.\n")
    content.append("  ")
    content.append(_format_init_command("xagent start", config_dir=config_dir), style="cyan")
    content.append("\n    Start the Agent with API; connect other channels on demand.\n")
    content.append("  ")
    content.append(_format_init_command("xagent channel <api|weixin> connect|disconnect", config_dir=config_dir), style="cyan")
    content.append("\n    Connect or disconnect one channel; also available in the Channel menu.\n")
    content.append("  ")
    content.append(_format_init_command("xagent web start", config_dir=config_dir), style="cyan")
    content.append("\n    Start the browser web client.\n")
    content.append("  ")
    content.append(_format_init_command("xagent web open", config_dir=config_dir), style="cyan")
    content.append("\n    Open the running web client in your browser.\n")
    content.append("  ")
    content.append(_format_init_command("xagent voice setup", config_dir=config_dir), style="cyan")
    content.append("\n    Configure the voice channel.\n")
    content.append("  ")
    content.append(_format_init_command("xagent status", config_dir=config_dir), style="cyan")
    content.append("\n    Show Agent readiness, channel states, memory, and tasks.\n")
    content.append("  ")
    content.append(_format_init_command("xagent logs -f", config_dir=config_dir), style="cyan")
    content.append("\n    Follow the Agent runtime log.\n")

    content.append("\nIntegrations:\n")
    content.append("  ")
    content.append(_format_init_command("xagent weixin setup", config_dir=config_dir), style="cyan")
    content.append("\n    Configure Weixin, restart the Agent to apply changes, then connect with ")
    content.append(_format_init_command("xagent channel weixin connect", config_dir=config_dir), style="cyan")
    content.append(".\n")

    content.append("\nInspect:\n")
    content.append("  ")
    content.append(_format_init_command("xagent memory list --days 7", config_dir=config_dir), style="cyan")
    content.append("\n    Show recent daily journals; use ")
    content.append(_format_init_command("xagent memory search <query>", config_dir=config_dir), style="cyan")
    content.append(" to search.\n")
    content.append("  ")
    content.append(_format_init_command("xagent config show", config_dir=config_dir), style="cyan")
    content.append("\n    Print config.yaml; use ")
    content.append(_format_init_command("xagent config validate", config_dir=config_dir), style="cyan")
    content.append(" to check it.\n")
    content.append("  ")
    content.append(_format_init_command("xagent doctor", config_dir=config_dir), style="cyan")
    content.append("\n    Check local readiness.\n")
    return content


def _launcher_options(*, initialized: bool, has_agents: bool = True) -> list[MenuOption]:
    disabled = frozenset()
    if not initialized:
        disabled = frozenset({"runtime", "channel", "inspect"})
    options = menu_options(MAIN_LAUNCHER_ROWS, disabled_keys=disabled)
    if has_agents:
        setup_row = SETUP_MENU_ROW if initialized else SETUP_MENU_ROW_INITIAL
        options.insert(
            5,
            MenuOption(setup_row.key, setup_row.title, setup_row.description),
        )
    return options

