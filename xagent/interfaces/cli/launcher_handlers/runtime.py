"""Launcher runtime handlers."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..overview import runtime_snapshot
from ..runtime import _launcher_args, handle_logs
from ..terminal_ui import MenuOption, ReturnToLauncherHome

LauncherHandler = Callable[[Path], int]


def _runtime_logs(config_dir: Path) -> int:
    args = _launcher_args(
        config_dir=str(config_dir),
        channels=None,
        json_output=False,
        lines=80,
        follow=True,
    )
    try:
        return handle_logs(args)
    except KeyboardInterrupt:
        return 0


def _action_start(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_start(
        _launcher_args(config_dir=str(config_dir), channels=None, json_output=False, lines=80, follow=False)
    )


def _action_stop(config_dir: Path) -> int:
    from .. import launcher as _lc
    from ..runtime import handle_stop

    return handle_stop(
        _launcher_args(config_dir=str(config_dir), channels=None, json_output=False, lines=80, follow=False)
    )


def _action_restart(config_dir: Path) -> int:
    from ..runtime import handle_restart

    return handle_restart(
        _launcher_args(config_dir=str(config_dir), channels=None, json_output=False, lines=80, follow=False)
    )


def _action_status(config_dir: Path) -> int:
    from ..runtime import handle_status

    return handle_status(
        _launcher_args(config_dir=str(config_dir), channels=None, json_output=False, lines=80, follow=False)
    )


RUNTIME_ACTION_HANDLERS: dict[str, LauncherHandler] = {
    "start": _action_start,
    "stop": _action_stop,
    "restart": _action_restart,
    "status": _action_status,
    "logs": _runtime_logs,
}


def dispatch_runtime_action(config_dir: Path, action: str) -> int:
    try:
        return RUNTIME_ACTION_HANDLERS[action](config_dir)
    except KeyError:
        print(f"Unknown runtime action: {action}")
        return 1


def _run_runtime_action(config_dir: Path, action: str) -> int:
    return dispatch_runtime_action(config_dir, action)


def _run_runtime_launcher(config_dir: Path) -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()
    try:
        while True:
            state = runtime_snapshot(config_dir)
            option = ui.select_menu(
                title="xAgent Runtime",
                subtitle=f"Agent: {state.get('state', 'stopped')} · {config_dir}",
                options=[
                    MenuOption(
                        "start",
                        "Start",
                        "Start the Agent with API; connect other channels on demand.",
                    ),
                    MenuOption("stop", "Stop", "Stop the Agent and all its channels."),
                    MenuOption("restart", "Restart", "Restart the Agent to apply configuration changes."),
                    MenuOption("status", "Status", "Show readiness, channels, memory, and tasks."),
                    MenuOption("logs", "Logs", "Follow the Agent runtime log."),
                    MenuOption("back", "Back", "Return to the main launcher."),
                ],
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if option is None or option.key == "back":
                ui.clear()
                return 0
            ui.clear()
            exit_code = _run_runtime_action(config_dir, str(option.key))
            if exit_code:
                ui.print_panel(f"Runtime action exited with status {exit_code}.", title="Runtime")
            ui.pause("Press Enter to return to Runtime")
    except ReturnToLauncherHome:
        ui.clear()
        return 0