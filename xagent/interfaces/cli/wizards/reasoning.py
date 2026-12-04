"""Reasoning-mode prompts shared by first-time setup and launcher edit flows."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from ....core.providers import (
    PROVIDER_CUSTOM,
    ReasoningConfig,
    normalize_provider_name,
    provider_model_api,
    reasoning_capability,
)
from ..terminal_ui import MenuOption, TerminalUI
from .menu_helpers import menu_option_rows

if TYPE_CHECKING:
    from ..setup import InitPromptSurface


def collect_reasoning_from_surface(
    surface: InitPromptSurface,
    *,
    provider: str,
    model_api: str,
) -> Optional[ReasoningConfig]:
    capability = reasoning_capability(provider, model_api or None)
    if not capability.supported:
        return None

    mode = surface.select_option(
        "Reasoning mode",
        ("default", "custom"),
        descriptions={
            "default": "Follow the model default without sending reasoning controls (recommended).",
            "custom": "Enable reasoning with an explicit strength.",
        },
        default_index=0,
    )
    if mode == "default":
        return None

    control = capability.controls[0]
    if len(capability.controls) > 1:
        control = surface.select_option(
            "Reasoning strength control",
            capability.controls,
            descriptions={
                "effort": "Use the provider's adaptive discrete effort level.",
                "budget_tokens": "Use a fixed thinking-token budget for older models.",
            },
            default_index=0,
        )
    if control == "effort":
        default_index = (
            capability.effort_values.index("medium")
            if "medium" in capability.effort_values
            else 0
        )
        effort = surface.select_option(
            "Reasoning effort",
            capability.effort_values,
            default_index=default_index,
        )
        return ReasoningConfig(enabled=True, effort=effort)

    minimum = capability.min_budget_tokens or 1
    default_budget = max(minimum, 4096)
    raw_budget = surface.prompt_text(
        "Reasoning token budget",
        default=str(default_budget),
    ).strip()
    try:
        budget_tokens = int(raw_budget)
    except ValueError as exc:
        raise ValueError("Reasoning token budget must be an integer") from exc
    if budget_tokens < minimum:
        raise ValueError(f"Reasoning token budget must be at least {minimum}")
    return ReasoningConfig(enabled=True, budget_tokens=budget_tokens)


def prompt_reasoning_config_terminal_ui(
    ui: TerminalUI,
    *,
    provider: str,
    model_api: Optional[str],
    model: str,
    current_provider_config: dict[str, Any],
) -> tuple[bool, Optional[ReasoningConfig]]:
    capability = reasoning_capability(provider, model_api, model)
    if not capability.supported:
        return True, None

    target_api = provider_model_api({
        "name": provider,
        **({"model_api": model_api} if provider == PROVIDER_CUSTOM and model_api else {}),
    })
    same_provider_api = (
        normalize_provider_name(current_provider_config.get("name")) == provider
        and provider_model_api(current_provider_config) == target_api
    )
    current_reasoning = (
        current_provider_config.get("reasoning")
        if same_provider_api and isinstance(current_provider_config.get("reasoning"), dict)
        else None
    )
    current_mode = "default"
    if current_reasoning is not None:
        current_mode = "custom" if current_reasoning.get("enabled") is True else "disabled"
    modes = ("default", "custom")
    choice = ui.select_menu(
        title="xAgent Setup / Reasoning",
        subtitle="Choose whether xAgent sends explicit reasoning controls.",
        options=[
            MenuOption(
                "default",
                "Default",
                "Follow the model default without sending reasoning controls (recommended).",
            ),
            MenuOption("custom", "Custom", "Enable reasoning with an explicit strength."),
        ],
        default_index=modes.index(current_mode) if current_mode in modes else 0,
    )
    if choice is None:
        return False, None
    if choice.key == "default":
        return True, None

    control = capability.controls[0]
    if len(capability.controls) > 1:
        current_control = "budget_tokens" if current_reasoning and "budget_tokens" in current_reasoning else "effort"
        control_choice = ui.select_menu(
            title="xAgent Setup / Reasoning Strength",
            options=menu_option_rows(
                capability.controls,
                {
                    "effort": "Adaptive discrete effort for current models.",
                    "budget_tokens": "Fixed thinking-token budget for legacy models.",
                },
            ),
            default_index=capability.controls.index(current_control),
        )
        if control_choice is None:
            return False, None
        control = str(control_choice.key)

    if control == "effort":
        current_effort = str((current_reasoning or {}).get("effort") or "")
        default_effort = current_effort if current_effort in capability.effort_values else (
            "medium" if "medium" in capability.effort_values else capability.effort_values[0]
        )
        effort_choice = ui.select_menu(
            title="xAgent Setup / Reasoning Effort",
            options=menu_option_rows(capability.effort_values),
            default_index=capability.effort_values.index(default_effort),
        )
        if effort_choice is None:
            return False, None
        return True, ReasoningConfig(enabled=True, effort=str(effort_choice.key))

    minimum = capability.min_budget_tokens or 1
    current_budget = (current_reasoning or {}).get("budget_tokens")
    default_budget = current_budget if isinstance(current_budget, int) else max(minimum, 4096)
    raw_budget = ui.ask_text(
        "Reasoning token budget",
        default=str(default_budget),
        subtitle=f"Enter an integer of at least {minimum}.",
    ).strip()
    try:
        budget_tokens = int(raw_budget or default_budget)
    except ValueError:
        ui.print_panel("Reasoning token budget must be an integer.", title="Setup", border_style="red")
        return False, None
    if budget_tokens < minimum:
        ui.print_panel(
            f"Reasoning token budget must be at least {minimum}.",
            title="Setup",
            border_style="red",
        )
        return False, None
    return True, ReasoningConfig(enabled=True, budget_tokens=budget_tokens)