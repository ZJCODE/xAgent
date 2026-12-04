"""Launcher web handlers."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..runtime import _launcher_args
from ..terminal_ui import MenuOption, ReturnToLauncherHome
from ..web_client import web_client_config, web_client_paths
from .common import _launcher_config_snapshot

WebHandler = Callable[[Path], int]


def _web_client_is_enabled(config_dir: Path) -> bool:
    config = _launcher_config_snapshot(config_dir)
    return bool(web_client_config(config).get("enabled", True))


def _web_client_is_running(config_dir: Path) -> bool:
    from .. import launcher as _lc

    del config_dir
    return _lc.running_pid(web_client_paths().pid_path) is not None


def _web_client_actions(config_dir: Path) -> list[MenuOption]:
    client_ready = _web_client_is_enabled(config_dir)
    client_running = client_ready and _web_client_is_running(config_dir)
    unavailable_description = "Enable web before starting the web client."
    if not client_ready:
        open_description = "Enable web before opening the browser client."
    elif not client_running:
        open_description = "Start the web client before opening it."
    else:
        open_description = "Open the running web client in your browser."

    return [
        MenuOption("open", "Open", open_description, disabled=not client_running),
        MenuOption(
            "start",
            "Start",
            "Start the web client." if client_ready else unavailable_description,
            disabled=not client_ready,
        ),
        MenuOption("stop", "Stop", "Stop the web client."),
        MenuOption(
            "restart",
            "Restart",
            "Restart the web client." if client_ready else unavailable_description,
            disabled=not client_ready,
        ),
        MenuOption("logs", "Logs", "View and follow the latest log output in real time."),
        MenuOption("back", "Back", "Return to the main launcher."),
    ]


def _web_start(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_web_start(
        _launcher_args(
            config_dir=str(config_dir),
            host=None,
            port=None,
            api_url=None,
            open_browser=False,
        )
    )


def _web_restart(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_web_restart(
        _launcher_args(
            config_dir=str(config_dir),
            host=None,
            port=None,
            api_url=None,
            open_browser=False,
        )
    )


def _web_logs(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_web_logs(
        _launcher_args(
            config_dir=str(config_dir),
            lines=80,
            follow=False,
        )
    )


def _web_open(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_web_open(_launcher_args(config_dir=str(config_dir)))


def _web_stop(config_dir: Path) -> int:
    from .. import launcher as _lc

    return _lc.handle_web_stop(_launcher_args(config_dir=str(config_dir)))


WEB_ACTION_HANDLERS: dict[str, WebHandler] = {
    "open": _web_open,
    "start": _web_start,
    "stop": _web_stop,
    "restart": _web_restart,
    "logs": _web_logs,
}


def dispatch_web_action(config_dir: Path, action: str) -> int:
    try:
        return WEB_ACTION_HANDLERS[action](config_dir)
    except KeyError:
        print(f"Unknown web client action: {action}")
        return 1


def _run_web_action(config_dir: Path, action: str) -> int:
    return dispatch_web_action(config_dir, action)


def _run_web_launcher(config_dir: Path) -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()

    try:
        while True:
            option = ui.select_menu(
                title="xAgent Web UI",
                subtitle=f"Runtime: {config_dir}",
                options=_web_client_actions(config_dir),
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if option is None or option.key == "back":
                ui.clear()
                return 0
            ui.clear()
            exit_code = _run_web_action(config_dir, str(option.key))
            if exit_code != 0:
                ui.print_panel(f"Web client action exited with status {exit_code}.", title="Web UI")
            ui.pause("Press Enter to return to Web UI")
    except ReturnToLauncherHome:
        ui.clear()
        return 0