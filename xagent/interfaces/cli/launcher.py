"""Interactive launcher orchestration (handlers live in :mod:`.launcher_handlers`)."""

from __future__ import annotations

from .launcher_handlers.agents import (
    _agent_launcher_options,
    _agent_selection_options,
    _run_agent_launcher,
)
from .launcher_handlers.channels import (
    _channel_runtime_snapshot,
    _launcher_channel_options,
    _managed_channel_actions,
    _run_channel_launcher,
    _run_managed_channel_action,
    _run_managed_channel_launcher,
)
from .launcher_handlers.common import (
    _active_agent_context,
    _launcher_help_content,
    _launcher_options,
    _launcher_overview_subtitle,
)
from .launcher_handlers.inspect import _run_inspect_launcher
from .launcher_handlers.interactive import _run_interactive_launcher
from .launcher_handlers.runtime import _run_runtime_launcher
from .launcher_handlers.setup_partial import (
    run_image_generation_config as _run_image_generation_config_launcher,
    run_model_config as _run_model_config_launcher,
    run_observability_config as _run_observability_config_launcher,
    run_search_config as _run_search_config_launcher,
)
from .launcher_handlers.setup_ui import (
    _run_partial_update_launcher,
    _run_resetup_launcher,
    _run_voice_config_launcher,
)
from .launcher_handlers.web import (
    _run_web_action,
    _run_web_launcher,
    _web_client_actions,
)

# Handlers lazy-import this module so tests can patch symbols on ``launcher``.
from .agent_runtime import handle_channel_connection, runtime_status
from .overview import build_runtime_overview, runtime_snapshot
from .processes import running_pid
from .runtime import (
    handle_messages,
    handle_start,
    handle_web_logs,
    handle_web_open,
    handle_web_restart,
    handle_web_start,
    handle_web_stop,
)
from .setup import handle_init
from .terminal_ui import TerminalUI
from .wizards import required_feature_api_key as _required_feature_api_key
from .wizards import terminal_select_model_option as _terminal_select_model_option

__all__ = [
    "_active_agent_context",
    "_agent_launcher_options",
    "_agent_selection_options",
    "_channel_runtime_snapshot",
    "_launcher_channel_options",
    "_launcher_help_content",
    "_launcher_options",
    "_launcher_overview_subtitle",
    "_managed_channel_actions",
    "_run_agent_launcher",
    "_run_channel_launcher",
    "_run_image_generation_config_launcher",
    "_run_inspect_launcher",
    "_run_interactive_launcher",
    "_run_managed_channel_action",
    "_run_managed_channel_launcher",
    "_run_model_config_launcher",
    "_run_observability_config_launcher",
    "_run_partial_update_launcher",
    "_run_resetup_launcher",
    "_run_runtime_launcher",
    "_run_search_config_launcher",
    "_run_voice_config_launcher",
    "_run_web_action",
    "_run_web_launcher",
    "_web_client_actions",
]