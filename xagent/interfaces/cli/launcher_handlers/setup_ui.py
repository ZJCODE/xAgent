"""Launcher setup_ui handlers."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from ....core.providers import model_api_uses_openai_client
from ....tools.search_tool import is_placeholder_api_key
from ..config_editor import load_config, prepare_voice_preset_update
from ..overview import build_runtime_overview
from ..setup import build_voice_setup_schema, handle_init, SETUP_EXIT_CANCELLED
from ..channels import voice_config
from ..launcher_menus import PARTIAL_UPDATE_ROWS, VOICE_RESETUP_ROWS, menu_options
from ..runtime import _launcher_args
from ..terminal_ui import MenuOption, ReturnToLauncherHome, TerminalUI
from ..wizards.config_apply import apply_config_update
from .common import _launcher_config_snapshot, _launcher_overview_subtitle, _voice_is_configured
from .setup_partial import current_model_api


def _voice_resetup_options(config: dict[str, Any]) -> list[MenuOption]:
    voice_configured = _voice_is_configured(config)
    disable_description = "Remove channels.voice from config." if voice_configured else "Voice is already disabled."
    disabled_keys = frozenset() if voice_configured else frozenset({"voice", "interruptions", "disable"})
    options = menu_options(VOICE_RESETUP_ROWS, disabled_keys=disabled_keys)
    return [
        MenuOption(option.key, option.title, disable_description if option.key == "disable" else option.description,
                   disabled=option.disabled)
        for option in options
    ]


def _observability_supported(config: dict[str, Any]) -> bool:
    return model_api_uses_openai_client(current_model_api(config))


def _partial_update_options(config_dir: Path) -> list[MenuOption]:
    config = _launcher_config_snapshot(config_dir)
    observability_available = _observability_supported(config)
    observability_description = (
        "Enable or update Langfuse observability for OpenAI-compatible model APIs."
        if observability_available
        else "Requires an OpenAI-compatible model API. Update Model first."
    )
    observability_disabled = frozenset() if observability_available else frozenset({"observability"})
    options = menu_options(PARTIAL_UPDATE_ROWS, disabled_keys=observability_disabled)
    return [
        MenuOption(
            option.key,
            option.title,
            observability_description if option.key == "observability" else option.description,
            disabled=option.disabled,
        )
        for option in options
    ]


def _voice_summary_subtitle(config: dict[str, Any]) -> str:
    voice = voice_config(config)
    if not voice:
        return "Voice is disabled."
    api_key = str(voice.get("api_key") or "").strip()
    credential = "configured" if api_key and not is_placeholder_api_key(api_key) else "placeholder"
    mode = str(voice.get("interruptions", False)).lower()
    return f"Provider: Soniox\nInterruptions: {mode}\nAPI key: {credential}"


def _run_voice_config_launcher(ui: TerminalUI, config_dir: Path) -> None:
    while True:
        try:
            config = load_config(config_dir)
        except Exception as exc:
            ui.print_panel(f"Cannot load config: {exc}", title="Setup", border_style="red")
            return
        option = ui.select_menu(
            title="xAgent Setup / Voice",
            subtitle=_voice_summary_subtitle(config),
            options=_voice_resetup_options(config),
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if option is None or option.key == "back":
            return
        ui.clear()
        if option.key == "api_key":
            current = voice_config(config)
            existing_key = str(current.get("api_key") or "").strip()
            has_existing = bool(existing_key) and not is_placeholder_api_key(existing_key)
            value = ui.ask_text(
                "Soniox API key",
                secret=True,
                subtitle="Leave blank to keep the existing key." if has_existing else "",
            ).strip()
            if not value and not has_existing:
                ui.print_panel("Soniox API key is required to enable voice.", title="Setup")
                continue
            try:
                update = prepare_voice_preset_update(
                    config,
                    provider="soniox",
                    api_key=value or None,
                )
            except Exception as exc:
                ui.print_panel(f"Voice update is invalid: {exc}", title="Setup", border_style="red")
                continue
            apply_config_update(ui, config_dir, update, return_home_on_success=True)
        elif option.key in {"voice", "interruptions"}:
            current = voice_config(config)
            voice_schema = build_voice_setup_schema(config)
            update_kwargs: dict[str, Any] = {"provider": "soniox"}
            if option.key == "voice":
                rows = [
                    MenuOption(
                        str(item.get("id")),
                        str(item.get("label") or item.get("id")),
                        str(item.get("description") or ""),
                    )
                    for item in (voice_schema.get("voice_options") or [])
                    if item.get("id")
                ]
                choice = ui.select_menu(
                    title="Speaking voice",
                    subtitle="Choose a Soniox shared voice.",
                    options=rows,
                    footer="↑/↓ Move • Enter Select  •  q Back",
                )
                if choice is None:
                    continue
                update_kwargs["voice"] = choice.key
            elif option.key == "interruptions":
                choice = ui.select_menu(
                    title="Allow interruptions",
                    subtitle="Echo protection remains active when interruptions are enabled.",
                    options=[
                        MenuOption("true", "On", "Allow barge-in when speech is detected."),
                        MenuOption("false", "Off", "Use turn-taking during thinking and playback."),
                    ],
                    footer="↑/↓ Move • Enter Select  •  q Back",
                )
                if choice is None:
                    continue
                update_kwargs["interruptions"] = choice.key == "true"
            try:
                update = prepare_voice_preset_update(config, **update_kwargs)
            except Exception as exc:
                ui.print_panel(f"Voice update is invalid: {exc}", title="Setup", border_style="red")
                continue
            apply_config_update(ui, config_dir, update, return_home_on_success=True)
        elif option.key == "disable":
            try:
                update = prepare_voice_preset_update(config, provider="none")
            except Exception as exc:
                ui.print_panel(f"Voice update is invalid: {exc}", title="Setup", border_style="red")
                continue
            apply_config_update(ui, config_dir, update, return_home_on_success=True)


def _run_partial_update_launcher(ui: TerminalUI, config_dir: Path) -> None:
    while True:
        overview = build_runtime_overview(config_dir)
        option = ui.select_menu(
            title="xAgent Setup / Edit Setup",
            subtitle=_launcher_overview_subtitle(overview),
            options=_partial_update_options(config_dir),
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if option is None or option.key == "back":
            ui.clear()
            return
        ui.clear()
        should_pause = False
        from .. import launcher as _lc

        runner = {
            "model": _lc._run_model_config_launcher,
            "observability": _lc._run_observability_config_launcher,
            "search": _lc._run_search_config_launcher,
            "image_generation": _lc._run_image_generation_config_launcher,
        }.get(option.key)
        if runner is not None:
            should_pause = runner(ui, config_dir)
        elif option.key == "voice":
            _run_voice_config_launcher(ui, config_dir)
        if should_pause is True:
            ui.pause("Press Enter to return to Edit Setup")


def _run_resetup_launcher(config_dir: Path) -> int:
    from .. import launcher as _lc

    ui = _lc.TerminalUI()
    try:
        while True:
            overview = build_runtime_overview(config_dir)
            option = ui.select_menu(
                title="xAgent Setup",
                subtitle=_launcher_overview_subtitle(overview),
                options=[
                    MenuOption(
                        "partial",
                        "Edit Setup",
                        "Update model, search, image generation, observability, or voice settings.",
                    ),
                    MenuOption("full", "Full Setup", "Run the full setup flow again."),
                    MenuOption("back", "Back", "Return to the main launcher."),
                ],
                footer="↑/↓ Move • Enter Select  •  q Back",
            )
            if option is None or option.key == "back":
                ui.clear()
                return 0
            ui.clear()
            if option.key == "full":
                exit_code = _lc.handle_init(_launcher_args(config_dir=str(config_dir), force=True, schema=False))
                if exit_code == 0:
                    ui.clear()
                    return 0
                ui.pause("Press Enter to return to Setup")
            elif option.key == "partial":
                _lc._run_partial_update_launcher(ui, config_dir)
    except ReturnToLauncherHome:
        ui.clear()
        return 0

