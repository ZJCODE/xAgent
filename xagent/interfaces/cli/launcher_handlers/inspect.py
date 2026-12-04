"""Launcher inspect handlers."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional
from ...base import BaseAgentConfig
from ..runtime import _launcher_args, handle_config, handle_identity, handle_memory, handle_messages
from ..terminal_ui import ReturnToLauncherHome, TerminalUI
from ..launcher_menus import (
    INSPECT_CONFIG_ROWS,
    INSPECT_IDENTITY_ROWS,
    INSPECT_MEMORY_ROWS,
    INSPECT_MESSAGE_ROWS,
    INSPECT_SKILLS_ROWS,
    INSPECT_TASKS_ROWS,
    INSPECT_TOP_LEVEL_ROWS,
    menu_options,
)
from ..wizard_prompts import prompt_positive_int_terminal_ui
from ..setup import DEFAULT_MEMORY_LIST_DAYS, DEFAULT_MESSAGE_LIST_COUNT, MEMORY_LIST_DAY_CHOICES, MESSAGE_LIST_COUNT_CHOICES
def _print_skills_summary(config_dir: Path) -> int:
    root = config_dir / BaseAgentConfig.SKILLS_DIRNAME
    if not root.exists():
        print(f"Skills root: {root}")
        print("Skills: not found")
        return 0

    from ...components.skills import SkillsStorageLocal

    storage = SkillsStorageLocal(root, seed_builtins=False)
    info = storage.info()
    print(f"Skills root: {info['root']}")
    print(f"Total: {info['count']}")
    print(f"Enabled: {info['enabled_count']}")
    print(f"Disabled: {info['disabled_count']}")
    print(f"Invalid: {info['invalid_count']}")
    return 0


def _print_skills_list(config_dir: Path) -> int:
    root = config_dir / BaseAgentConfig.SKILLS_DIRNAME
    if not root.exists():
        print(f"Skills root: {root}")
        print("No skills found.")
        return 0

    from ...components.skills import SkillsStorageLocal

    storage = SkillsStorageLocal(root, seed_builtins=False)
    skills = storage.list_skills(include_disabled=True, include_invalid=True)
    if not skills:
        print("No skills found.")
        return 0
    for skill in skills:
        state = "enabled" if skill.enabled else "disabled"
        validity = "valid" if skill.valid else "invalid"
        print(f"{skill.name} [{state}, {validity}]")
        print(f"  file: {skill.skill_file}")
        if skill.description:
            print(f"  description: {skill.description}")
    return 0


def _print_skills_search(config_dir: Path, query: str) -> int:
    query = query.strip()
    if not query:
        print("Search query is required.")
        return 1
    root = config_dir / BaseAgentConfig.SKILLS_DIRNAME
    if not root.exists():
        print("No skills found.")
        return 0

    from ...components.skills import SkillsStorageLocal

    storage = SkillsStorageLocal(root, seed_builtins=False)
    results = storage.search(query).get("results", [])
    if not results:
        print("No matching skill files.")
        return 0
    for item in results:
        print(item.get("path", ""))
        snippet = str(item.get("snippet") or "").strip()
        if snippet:
            print(f"  {snippet}")
    return 0


def _print_skills_validation(config_dir: Path) -> int:
    root = config_dir / BaseAgentConfig.SKILLS_DIRNAME
    if not root.exists():
        print(f"Skills root: {root}")
        print("No skills found.")
        return 0

    from ...components.skills import SkillsStorageLocal

    storage = SkillsStorageLocal(root, seed_builtins=False)
    validation = storage.validate_all()
    if validation.get("valid"):
        print("Skills OK")
        return 0
    print("Skills validation failed:")
    for item in validation.get("skills", []):
        if item.get("valid"):
            continue
        print(f"- {item.get('name') or item.get('path')}")
        for error in item.get("errors", []):
            print(f"  {error.get('path')}: {error.get('message')}")
    return 1


def _task_summary(records: list[Any]) -> tuple[int, int, int, int]:
    scheduled = sum(1 for record in records if record.status in {"active", "paused"})
    failed = sum(1 for record in records if record.state == "failed")
    archived = sum(1 for record in records if record.state == "completed")
    return len(records), scheduled, failed, archived


def _print_tasks_summary(config_dir: Path) -> int:
    root = config_dir / BaseAgentConfig.TASKS_DIRNAME
    if not root.exists():
        print(f"Tasks root: {root}")
        print("Tasks: not found")
        return 0

    from ...core.runtime import list_task_records

    records = list_task_records(root, include_archived=True)
    total, scheduled, failed, archived = _task_summary(records)
    print(f"Tasks root: {root}")
    print(f"Total: {total}")
    print(f"Scheduled: {scheduled}")
    print(f"Needs attention: {failed}")
    print(f"Archive: {archived}")
    return 0


def _format_task_record(record: Any) -> str:
    label = record.title or record.content or record.task_id
    if len(label) > 96:
        label = label[:93] + "..."
    channel = record.delivery_channel or "local"
    return (
        f"{record.task_id} [{record.state}] "
        f"{record.run_at.isoformat(sep=' ')} "
        f"{record.task_type or 'task'} via {channel} - {label}"
    )


def _print_tasks_list(config_dir: Path, *, scope: str) -> int:
    root = config_dir / BaseAgentConfig.TASKS_DIRNAME
    if not root.exists():
        print(f"Tasks root: {root}")
        print("No tasks found.")
        return 0

    from ...core.runtime import list_archived_task_records, list_task_records

    current = list_task_records(root)
    if scope == "scheduled":
        records = [record for record in current if record.status in {"active", "paused"}]
    elif scope == "attention":
        records = [record for record in current if record.status == "failed"]
    elif scope == "archive":
        records = list_archived_task_records(root)
    else:
        records = [*current, *list_archived_task_records(root)]
    if not records:
        print("No tasks found.")
        return 0
    for record in records:
        print(_format_task_record(record))
    return 0


def _prompt_message_list_count_terminal_ui(ui: TerminalUI) -> Optional[int]:
    return prompt_positive_int_terminal_ui(
        ui,
        label="Recent message count",
        subtitle="Choose how many recent stored messages to print.",
        choices=MESSAGE_LIST_COUNT_CHOICES,
        default=DEFAULT_MESSAGE_LIST_COUNT,
        option_description=lambda count: f"Show the latest {count} stored messages.",
    )


def _prompt_memory_list_days_terminal_ui(ui: TerminalUI) -> Optional[int]:
    return prompt_positive_int_terminal_ui(
        ui,
        label="Recent daily journal days",
        subtitle="Choose how many natural days to scan for daily journals.",
        choices=MEMORY_LIST_DAY_CHOICES,
        default=DEFAULT_MEMORY_LIST_DAYS,
        default_index=1,
        option_description=lambda days: f"Show existing daily journals from the last {days} day(s).",
    )


def _run_inspect_section(
    ui: TerminalUI,
    config_dir: Path,
    title: str,
    actions: Sequence[MenuOption],
    run_action: Callable[[str], Optional[int]],
) -> None:
    while True:
        option = ui.select_menu(
            title=f"xAgent Inspect / {title}",
            subtitle=f"Runtime: {config_dir}",
            options=actions,
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if option is None or option.key == "back":
            ui.clear()
            return

        ui.clear()
        exit_code = run_action(option.key)
        if exit_code is None:
            continue
        if exit_code != 0:
            ui.print_panel(f"{title} action exited with status {exit_code}.", title="Inspect")
        ui.pause(f"Press Enter to return to {title}")


def _run_config_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_CONFIG_ROWS)
    _run_inspect_section(
        ui,
        config_dir,
        "Config",
        actions,
        lambda key: handle_config(_launcher_args(config_dir=str(config_dir), config_command=key)),
    )


def _run_identity_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_IDENTITY_ROWS)
    _run_inspect_section(
        ui,
        config_dir,
        "Identity",
        actions,
        lambda key: handle_identity(_launcher_args(config_dir=str(config_dir), identity_command=key)),
    )


def _run_memory_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_MEMORY_ROWS)

    def run_action(key: str) -> Optional[int]:
        if key == "stats":
            return handle_memory(
                _launcher_args(config_dir=str(config_dir), memory_command="stats", scope="all", yes=False)
            )
        if key == "list":
            days = _prompt_memory_list_days_terminal_ui(ui)
            if days is None:
                return None
            return handle_memory(
                _launcher_args(config_dir=str(config_dir), memory_command="list", days=days)
            )
        if key == "search":
            query = ui.ask_text("Memory search query").strip()
            if not query:
                return None
            return handle_memory(
                _launcher_args(config_dir=str(config_dir), memory_command="search", query=query, scope="all")
            )
        return None

    _run_inspect_section(ui, config_dir, "Memory", actions, run_action)


def _run_message_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_MESSAGE_ROWS)

    def run_action(key: str) -> Optional[int]:
        from .. import launcher as _lc

        if key == "stats":
            return _lc.handle_messages(_launcher_args(config_dir=str(config_dir), messages_command="stats"))
        count = _prompt_message_list_count_terminal_ui(ui)
        if count is None:
            return None
        return _lc.handle_messages(
            _launcher_args(config_dir=str(config_dir), messages_command="list", count=count, offset=0)
        )

    _run_inspect_section(ui, config_dir, "Message", actions, run_action)


def _run_skills_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_SKILLS_ROWS)

    def run_action(key: str) -> Optional[int]:
        if key == "summary":
            return _print_skills_summary(config_dir)
        if key == "list":
            return _print_skills_list(config_dir)
        if key == "search":
            query = ui.ask_text("Skill search query").strip()
            if not query:
                return None
            return _print_skills_search(config_dir, query)
        return _print_skills_validation(config_dir)

    _run_inspect_section(ui, config_dir, "Skills", actions, run_action)


def _run_tasks_inspect_launcher(ui: TerminalUI, config_dir: Path) -> None:
    actions = menu_options(INSPECT_TASKS_ROWS)
    _run_inspect_section(
        ui,
        config_dir,
        "Tasks",
        actions,
        lambda key: _print_tasks_summary(config_dir)
        if key == "summary"
        else _print_tasks_list(config_dir, scope=key),
    )


def _run_inspect_launcher(config_dir: Path) -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()
    sections = menu_options(INSPECT_TOP_LEVEL_ROWS)

    launchers = {
        "config": _run_config_inspect_launcher,
        "identity": _run_identity_inspect_launcher,
        "memory": _run_memory_inspect_launcher,
        "message": _run_message_inspect_launcher,
        "skills": _run_skills_inspect_launcher,
        "tasks": _run_tasks_inspect_launcher,
    }

    try:
        while True:
            option = ui.select_menu(
                title="xAgent Inspect",
                subtitle=f"Runtime: {config_dir}",
                options=sections,
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if option is None or option.key == "back":
                ui.clear()
                return 0

            ui.clear()
            launchers[option.key](ui, config_dir)
    except ReturnToLauncherHome:
        ui.clear()
        return 0

