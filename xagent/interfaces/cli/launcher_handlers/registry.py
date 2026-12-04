"""Main launcher menu dispatch (domain handlers live in sibling modules)."""
from __future__ import annotations

from pathlib import Path


def run_main_menu_action(
    key: str,
    *,
    config_dir: Path,
    initialized: bool,
    has_agents: bool,
) -> str:
    """Return 'continue' | 'pause' after handling a main-menu key."""
    from .common import _launcher_help_content
    from .. import launcher as _lc
    from ..runtime import _launcher_args

    if key == "agent":
        _lc._run_agent_launcher()
        return "continue"
    if key == "runtime":
        _lc._run_runtime_launcher(config_dir)
        return "continue"
    if key == "setup":
        if initialized:
            _lc._run_resetup_launcher(config_dir)
            return "continue"
        exit_code = _lc.handle_init(_launcher_args(agent=None, config_dir=None, force=False, schema=False))
        return "continue" if exit_code == 0 else "pause"
    if key == "channel":
        _lc._run_channel_launcher(config_dir)
        return "continue"
    if key == "web":
        _lc._run_web_launcher(config_dir)
        return "continue"
    if key == "inspect":
        _lc._run_inspect_launcher(config_dir)
        return "continue"
    if key == "help":
        ui = _lc.TerminalUI()
        ui.print_panel(_launcher_help_content(config_dir=config_dir, initialized=initialized), title="xAgent Help")
        return "pause"
    return "continue"