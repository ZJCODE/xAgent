"""Menu row builders and model picker prompts shared by setup and launcher."""
from __future__ import annotations

from typing import Callable, Optional, Sequence

from ....core.providers import (
    PROVIDER_ANTHROPIC,
    PROVIDER_DEEPSEEK,
    PROVIDER_OPENAI,
    PROVIDER_QWEN,
)
from ..terminal_ui import MenuOption, TerminalUI


def _setup_catalog():
    from .. import setup as setup_module

    return setup_module


def menu_option_rows(options: Sequence[str], descriptions: Optional[dict[str, str]] = None) -> list[MenuOption]:
    option_descriptions = descriptions or {}
    return [
        MenuOption(
            key=option,
            title=option,
            description=option_descriptions.get(option, f"Use {option}."),
        )
        for option in options
    ]


def with_custom_model_option(options: Sequence[str]) -> tuple[str, ...]:
    custom_option = _setup_catalog().CUSTOM_MODEL_OPTION
    if custom_option in options:
        return tuple(options)
    values = list(options)
    values.append(custom_option)
    return tuple(values)


def model_option_rows(options: Sequence[str], descriptions: Optional[dict[str, str]] = None) -> list[MenuOption]:
    option_descriptions = dict(descriptions or {})
    option_descriptions[_setup_catalog().CUSTOM_MODEL_OPTION] = "Enter a custom model name now."
    return menu_option_rows(with_custom_model_option(options), option_descriptions)


def resolve_selected_model(
    selected_model: str,
    *,
    prompt_text: Callable[[str, Optional[str]], str],
) -> str:
    catalog = _setup_catalog()
    if selected_model == catalog.CUSTOM_MODEL_OPTION:
        custom_model = prompt_text("Custom model name", catalog.MODEL_PLACEHOLDER).strip()
        return custom_model or catalog.MODEL_PLACEHOLDER
    if selected_model == "Decide later":
        return catalog.MODEL_PLACEHOLDER
    return selected_model


def terminal_select_model_option(
    ui: TerminalUI,
    title: str,
    options: Sequence[str],
    *,
    descriptions: Optional[dict[str, str]] = None,
    default_index: int = 0,
    subtitle: str = "",
) -> str:
    choice = ui.select(
        label=title,
        subtitle=subtitle,
        options=model_option_rows(options, descriptions),
        default_index=default_index,
    )
    if choice is None:
        raise KeyboardInterrupt()
    return resolve_selected_model(
        choice.key,
        prompt_text=lambda prompt, default: ui.ask_text(prompt, default=default),
    )


def model_options_for_provider(provider: str) -> tuple[str, ...]:
    catalog = _setup_catalog()
    if provider == PROVIDER_OPENAI:
        return catalog.OPENAI_MODELS
    if provider == PROVIDER_ANTHROPIC:
        return catalog.ANTHROPIC_MODELS
    if provider == PROVIDER_DEEPSEEK:
        return catalog.DEEPSEEK_MODELS
    if provider == PROVIDER_QWEN:
        return catalog.QWEN_MODELS
    return (catalog.MODEL_PLACEHOLDER,)


def default_model_index(options: Sequence[str], current_model: str) -> int:
    try:
        return list(options).index(current_model)
    except ValueError:
        return 0


def provider_option_descriptions(kind: str) -> dict[str, str]:
    return {
        "none": f"Disable {kind}.",
        "openai": "Use OpenAI.",
        "anthropic": "Use Anthropic.",
        "deepseek": "Use DeepSeek.",
        "qwen": "Use Qwen / DashScope.",
        "soniox": "Use Soniox realtime voice.",
        "custom": "Choose STT and TTS providers separately.",
    }