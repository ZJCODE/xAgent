"""Launcher agents handlers."""
from __future__ import annotations

from pathlib import Path
from ..agents import AgentRegistryError, default_agent_dir, handle_agents, load_agent_registry, management_root, select_agent
from ...base import BaseAgentConfig
from ..runtime import _launcher_args
from ..setup import SETUP_EXIT_CANCELLED
from ..launcher_menus import AGENT_MENU_ROWS, menu_options
from ..terminal_ui import MenuOption, ReturnToLauncherHome, TerminalUI


def _agent_launcher_options(*, has_agents: bool) -> list[MenuOption]:
    disabled = frozenset() if has_agents else frozenset({"switch", "list", "delete"})
    return menu_options(AGENT_MENU_ROWS, disabled_keys=disabled)


def _agent_selection_options(registry, *, include_back: bool = False) -> list[MenuOption]:
    options = [
        MenuOption(
            key=name,
            title=f"{name} (active)" if name == registry.active_agent else name,
            description=str(entry.path),
        )
        for name, entry in sorted(registry.agents.items())
    ]
    if include_back:
        options.append(MenuOption("back", "Back", "Return to Agents."))
    return options


def _agent_list_text(registry) -> str:
    if not registry.agents:
        return "No agents are registered yet.\nCreate one with: xagent agents create default"
    lines = [f"Active: {registry.active_agent}", ""]
    for name, entry in sorted(registry.agents.items()):
        marker = "active" if name == registry.active_agent else "available"
        lines.append(f"{name} ({marker})")
        lines.append(f"  Path: {entry.path}")
    return "\n".join(lines)


def _agent_directory_has_contents(path: Path) -> bool:
    return path.exists() and path.is_dir() and any(path.iterdir())


def _confirm_agent_directory_delete(ui: TerminalUI, *, name: str, path: Path, verb: str) -> bool:
    confirmed = ui.confirm(
        f"{verb} agent '{name}' and delete all local data at {path}?",
        default=False,
    )
    return confirmed is True


def _run_agent_switch_launcher(ui: TerminalUI, registry) -> None:
    option = ui.select_menu(
        title="xAgent Agents / Switch",
        subtitle=f"Active: {registry.active_agent}",
        options=_agent_selection_options(registry, include_back=True),
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if option is None or option.key == "back":
        return
    try:
        select_agent(str(option.key))
        ui.print_panel(f"Active agent: {option.key}", title="Agents", border_style="green")
        raise ReturnToLauncherHome()
    except AgentRegistryError as exc:
        ui.print_panel(f"Cannot select agent: {exc}", title="Agents", border_style="red")
        ui.pause()


def _run_agent_delete_launcher(ui: TerminalUI, registry) -> None:
    option = ui.select_menu(
        title="xAgent Agents / Delete",
        subtitle="Deleting an agent removes its config, identity, memory, messages, workspace, skills, tasks, logs, and run state.",
        options=_agent_selection_options(registry, include_back=True),
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if option is None or option.key == "back":
        return
    name = str(option.key)
    entry = registry.agents[name]
    if not _confirm_agent_directory_delete(ui, name=name, path=entry.path, verb="Delete"):
        ui.print_panel("Delete cancelled.", title="Agents")
        ui.pause()
        return
    exit_code = handle_agents(_launcher_args(agents_action="remove", name=name, yes=True))
    if exit_code == 0:
        raise ReturnToLauncherHome()
    ui.pause("Press Enter to return to Agents")


def _run_agent_launcher() -> int:
    ui = TerminalUI()
    try:
        while True:
            try:
                registry = load_agent_registry()
                has_agents = bool(registry.agents)
                subtitle = f"Active: {registry.active_agent}\nRegistry: {BaseAgentConfig.DEFAULT_CONFIG_DIR}/agents.yaml"
            except AgentRegistryError as exc:
                registry = None
                has_agents = False
                subtitle = f"{exc}\nCreate your first agent to initialize the registry."
            option = ui.select_menu(
                title="xAgent Agents",
                subtitle=subtitle,
                options=_agent_launcher_options(has_agents=has_agents),
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if option is None or option.key == "back":
                ui.clear()
                return 0
            ui.clear()
            if option.key == "switch":
                if registry is not None:
                    _run_agent_switch_launcher(ui, registry)
                continue
            if option.key == "create":
                name = ui.ask_text(
                    "Agent name",
                    subtitle="Use lowercase letters, digits, hyphens, or underscores.",
                ).strip()
                if not name:
                    continue
                replace_existing = False
                try:
                    candidate_path = default_agent_dir(name)
                    replace_existing = _agent_directory_has_contents(candidate_path)
                    if replace_existing and not _confirm_agent_directory_delete(
                        ui,
                        name=name,
                        path=candidate_path,
                        verb="Replace existing directory for",
                    ):
                        ui.print_panel("Create cancelled.", title="Agents")
                        ui.pause()
                        continue
                except AgentRegistryError as exc:
                    ui.print_panel(f"Cannot create agent: {exc}", title="Agents", border_style="red")
                    ui.pause()
                    continue
                exit_code = handle_agents(
                    _launcher_args(agents_action="create", name=name, title=None, yes=replace_existing)
                )
                if exit_code == 0:
                    try:
                        select_agent(name)
                    except AgentRegistryError:
                        pass
                    raise ReturnToLauncherHome()
                if exit_code == SETUP_EXIT_CANCELLED:
                    # The setup wizard was cancelled; remain in Agents so
                    # the user can retry or choose another action.
                    continue
                ui.pause("Press Enter to return to Agents")
                continue
            if option.key == "delete":
                if registry is not None:
                    _run_agent_delete_launcher(ui, registry)
                continue
            if registry is None:
                ui.print_panel(
                    "No agents are registered yet.\nCreate one with: xagent agents create default",
                    title="Agents",
                )
            else:
                ui.print_panel(_agent_list_text(registry), title="Agents")
            ui.pause("Press Enter to return to Agents")
    except ReturnToLauncherHome:
        ui.clear()
        return 0

