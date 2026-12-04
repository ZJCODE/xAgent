"""Launcher interactive handlers."""
from __future__ import annotations

from ..runtime import _xagent_version_text
from .common import _launcher_options
from .registry import run_main_menu_action


def _run_interactive_launcher() -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()

    while True:
        _agent_name, config_dir, has_agents = _lc._active_agent_context()
        overview = _lc.build_runtime_overview(config_dir)
        initialized = overview.initialized
        option = ui.select_menu(
            title=f"xAgent {_xagent_version_text()}",
            subtitle=_lc._launcher_overview_subtitle(overview),
            options=_launcher_options(initialized=initialized, has_agents=has_agents),
            footer="↑/↓ Move • Enter Select  •  q Exit",
        )
        if option is None or option.key == "exit":
            ui.clear()
            return 0

        if option.disabled:
            ui.clear()
            message = (
                "This workflow needs a configured runtime first. Choose Agents, then Create Agent."
                if not has_agents
                else "This workflow needs a configured runtime first. Choose Setup to create config.yaml and identity.md."
            )
            ui.print_panel(
                message,
                title="Not Ready",
            )
            ui.pause()
            continue

        ui.clear()
        result = run_main_menu_action(
            str(option.key),
            config_dir=config_dir,
            initialized=initialized,
            has_agents=has_agents,
        )
        if result == "pause":
            ui.pause("Press Enter to return to the launcher")