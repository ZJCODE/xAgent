"""Partial setup wizards invoked from the launcher edit-setup flow."""
from __future__ import annotations

from typing import Any, Callable

from ....core.providers import (
    KNOWN_PROVIDERS,
    MODEL_API_OPENAI_CHAT_COMPLETIONS,
    PROVIDER_CUSTOM,
    PROVIDER_OPENAI,
    ReasoningConfig,
    model_api_uses_openai_client,
    normalize_provider_name,
    provider_base_url,
    provider_model_api,
)
from ....tools.search_tool import is_placeholder_api_key
from ..config_editor import (
    image_generation_provider_needs_feature_key,
    load_config,
    prepare_image_generation_provider_update,
    prepare_model_provider_update,
    prepare_observability_update,
    prepare_search_provider_update,
    provider_needs_feature_key,
)
from ..setup import (
    IMAGE_GENERATION_PROVIDERS,
    LANGFUSE_BASE_URL,
    LANGFUSE_PUBLIC_KEY_PLACEHOLDER,
    LANGFUSE_SECRET_KEY_PLACEHOLDER,
    MODEL_PLACEHOLDER,
    SEARCH_PROVIDERS,
)
from ..launcher_menus import OBSERVABILITY_RESETUP_ROWS, menu_options
from ..terminal_ui import MenuOption, TerminalUI
from ..wizards import (
    apply_config_update,
    default_model_index,
    feature_api_key_available,
    menu_option_rows,
    model_options_for_provider,
    prompt_reasoning_config_terminal_ui,
    provider_option_descriptions,
)
from pathlib import Path


def _required_feature_api_key(ui: TerminalUI, *, provider: str, feature: str) -> str | None:
    from .. import launcher as _lc

    return _lc._required_feature_api_key(ui, provider=provider, feature=feature)


def _terminal_select_model_option(ui: TerminalUI, *args, **kwargs) -> str | None:
    from .. import launcher as _lc

    return _lc._terminal_select_model_option(ui, *args, **kwargs)


def current_search_provider(config: dict[str, Any]) -> str:
    search = config.get("search")
    if not isinstance(search, dict):
        return "none"
    return str(search.get("provider") or "none").strip().lower()


def current_image_generation_provider(config: dict[str, Any]) -> str:
    image_generation = config.get("image_generation")
    if not isinstance(image_generation, dict):
        return "none"
    return str(image_generation.get("provider") or "none").strip().lower()


def current_model_provider(config: dict[str, Any]) -> str:
    provider = config.get("provider")
    if not isinstance(provider, dict):
        return PROVIDER_OPENAI
    return normalize_provider_name(provider.get("name")) or PROVIDER_OPENAI


def current_model_api(config: dict[str, Any]) -> str:
    provider = config.get("provider")
    if not isinstance(provider, dict):
        return MODEL_API_OPENAI_CHAT_COMPLETIONS
    try:
        return provider_model_api(provider)
    except Exception:
        return MODEL_API_OPENAI_CHAT_COMPLETIONS


def current_observability(config: dict[str, Any]) -> dict[str, Any]:
    observability = config.get("observability")
    return dict(observability) if isinstance(observability, dict) else {}


def observability_resetup_options(config: dict[str, Any]) -> list[MenuOption]:
    enabled = bool(current_observability(config).get("enabled", False))
    disable_description = (
        "Turn off Langfuse without deleting saved keys."
        if enabled
        else "Langfuse is already disabled."
    )
    disabled_keys = frozenset() if enabled else frozenset({"disable"})
    options = menu_options(OBSERVABILITY_RESETUP_ROWS, disabled_keys=disabled_keys)
    return [
        MenuOption(
            option.key,
            option.title,
            disable_description if option.key == "disable" else option.description,
            disabled=option.disabled,
        )
        for option in options
    ]


def run_search_config(ui: TerminalUI, config_dir: Path) -> bool:
    try:
        config = load_config(config_dir)
    except Exception as exc:
        ui.print_panel(f"Cannot load config: {exc}", title="Setup", border_style="red")
        return True
    current = current_search_provider(config)
    options = menu_option_rows(
        SEARCH_PROVIDERS + ("back",),
        provider_option_descriptions("search"),
    )
    choice = ui.select_menu(
        title="xAgent Setup / Search",
        subtitle=f"Current provider: {current}",
        options=options,
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if choice is None or choice.key == "back":
        return False
    api_key = None
    if provider_needs_feature_key(config, choice.key):
        current_key = str((config.get("search") or {}).get("api_key") or "") if isinstance(config.get("search"), dict) else ""
        if choice.key != current or is_placeholder_api_key(current_key):
            api_key = _required_feature_api_key(ui, provider=choice.key, feature="search")
            if api_key is None:
                return True
    try:
        update = prepare_search_provider_update(config, provider=choice.key, api_key=api_key)
    except Exception as exc:
        ui.print_panel(f"Search update is invalid: {exc}", title="Setup", border_style="red")
        return True
    return apply_config_update(ui, config_dir, update, return_home_on_success=True)


def run_image_generation_config(ui: TerminalUI, config_dir: Path) -> bool:
    try:
        config = load_config(config_dir)
    except Exception as exc:
        ui.print_panel(f"Cannot load config: {exc}", title="Setup", border_style="red")
        return True
    current = current_image_generation_provider(config)
    choice = ui.select_menu(
        title="xAgent Setup / Image Generation",
        subtitle=f"Current provider: {current}",
        options=menu_option_rows(
            IMAGE_GENERATION_PROVIDERS + ("back",),
            provider_option_descriptions("image generation"),
        ),
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if choice is None or choice.key == "back":
        return False
    api_key = None
    if image_generation_provider_needs_feature_key(config, choice.key):
        current_key = ""
        image_generation = config.get("image_generation")
        if isinstance(image_generation, dict):
            current_key = str(image_generation.get("api_key") or "")
        if choice.key != current or is_placeholder_api_key(current_key):
            api_key = _required_feature_api_key(ui, provider=choice.key, feature="image generation")
            if api_key is None:
                return True
    try:
        update = prepare_image_generation_provider_update(config, provider=choice.key, api_key=api_key)
    except Exception as exc:
        ui.print_panel(f"Image generation update is invalid: {exc}", title="Setup", border_style="red")
        return True
    return apply_config_update(ui, config_dir, update, return_home_on_success=True)


def run_model_config(ui: TerminalUI, config_dir: Path) -> bool:
    try:
        config = load_config(config_dir)
    except Exception as exc:
        ui.print_panel(f"Cannot load config: {exc}", title="Setup", border_style="red")
        return True

    current_provider = current_model_provider(config)
    provider_choice = ui.select_menu(
        title="xAgent Setup / Model",
        subtitle=f"Current provider: {current_provider}",
        options=menu_option_rows(KNOWN_PROVIDERS + ("back",), provider_option_descriptions("model")),
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if provider_choice is None or provider_choice.key == "back":
        return False
    provider = str(provider_choice.key)
    provider_config = config.get("provider") if isinstance(config.get("provider"), dict) else {}
    current_model = str(provider_config.get("model") or "").strip()

    model_api = None
    base_url = None
    supports_vision = None
    if provider == PROVIDER_CUSTOM:
        api_choice = ui.select_menu(
            title="xAgent Setup / Model API",
            subtitle=f"Current API: {current_model_api(config)}",
            options=menu_option_rows((
                "openai_chat_completions",
                "openai_responses",
                "anthropic_messages",
                "back",
            )),
            footer="↑/↓ Move • Enter Select  •  q Back",
        )
        if api_choice is None or api_choice.key == "back":
            return False
        model_api = str(api_choice.key)
        default_base_url = str(provider_config.get("base_url") or provider_base_url(PROVIDER_OPENAI if provider == PROVIDER_OPENAI else provider, model_api))
        ui.clear()
        base_url = ui.ask_text("Custom provider base URL", default=default_base_url).strip() or default_base_url
        supports_vision = ui.confirm(
            "Does this custom provider support image URL input?",
            default=bool(provider_config.get("supports_vision", False)),
        )
        if supports_vision is None:
            return False
        model = ui.ask_text("Model", default=current_model or MODEL_PLACEHOLDER).strip() or MODEL_PLACEHOLDER
    else:
        model_options = model_options_for_provider(provider)
        model = _terminal_select_model_option(
            ui,
            "Model",
            model_options,
            default_index=default_model_index(model_options, current_model),
            subtitle=f"Choose a {provider} model.",
        )
        base_url = provider_base_url(provider)

    reasoning_completed, reasoning = prompt_reasoning_config_terminal_ui(
        ui,
        provider=provider,
        model_api=model_api,
        model=model,
        current_provider_config=provider_config,
    )
    if not reasoning_completed:
        return False

    api_key = ui.ask_text(
        f"{provider.title()} API key",
        secret=True,
        subtitle="Leave blank to keep the existing key or fill it later.",
    ).strip() or None

    search_api_key = None
    search_provider = current_search_provider(config)
    if search_provider != "none" and search_provider != provider and not feature_api_key_available(config, "search", search_provider):
        search_api_key = _required_feature_api_key(ui, provider=search_provider, feature="search")
        if search_api_key is None:
            return True

    image_generation_api_key = None
    image_provider = current_image_generation_provider(config)
    if (
        image_provider != "none"
        and image_provider != provider
        and not feature_api_key_available(config, "image_generation", image_provider)
    ):
        image_generation_api_key = _required_feature_api_key(
            ui, provider=image_provider, feature="image generation"
        )
        if image_generation_api_key is None:
            return True

    try:
        update = prepare_model_provider_update(
            config,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            model_api=model_api,
            supports_vision=supports_vision,
            reasoning=reasoning,
            search_api_key=search_api_key,
            image_generation_api_key=image_generation_api_key,
        )
    except Exception as exc:
        ui.print_panel(f"Model update is invalid: {exc}", title="Setup", border_style="red")
        return True
    return apply_config_update(ui, config_dir, update, return_home_on_success=True)


def run_observability_config(ui: TerminalUI, config_dir: Path) -> bool:
    try:
        config = load_config(config_dir)
    except Exception as exc:
        ui.print_panel(f"Cannot load config: {exc}", title="Setup", border_style="red")
        return True

    model_api = current_model_api(config)
    if not model_api_uses_openai_client(model_api):
        ui.print_panel(
            "Langfuse observability requires an OpenAI-compatible model API.\n"
            "Update Model to OpenAI, Responses, or a compatible custom endpoint first.",
            title="Setup",
        )
        return True

    observability = current_observability(config)
    enabled = bool(observability.get("enabled", False))
    provider = str(observability.get("provider") or "langfuse").strip().lower() if enabled else "none"
    current_base_url = str(observability.get("base_url") or LANGFUSE_BASE_URL).strip() or LANGFUSE_BASE_URL

    choice = ui.select_menu(
        title="xAgent Setup / Observability",
        subtitle=f"Status: {'enabled' if enabled else 'not enabled'}\nProvider: {provider}\nBase URL: {current_base_url}",
        options=observability_resetup_options(config),
        footer="↑/↓ Move • Enter Select  •  q Back",
    )
    if choice is None or choice.key == "back":
        return False

    try:
        if choice.key == "disable":
            update = prepare_observability_update(config, enabled=False)
        else:
            current_public_key = str(observability.get("public_key") or "").strip()
            current_secret_key = str(observability.get("secret_key") or "").strip()
            public_key = (
                ui.ask_text(
                    "Langfuse public key",
                    default=current_public_key or LANGFUSE_PUBLIC_KEY_PLACEHOLDER,
                    subtitle="Leave the placeholder if you want to fill this in later.",
                ).strip()
                or current_public_key
                or LANGFUSE_PUBLIC_KEY_PLACEHOLDER
            )
            secret_key = ui.ask_secret("Langfuse secret key").strip() or current_secret_key or LANGFUSE_SECRET_KEY_PLACEHOLDER
            base_url = (
                ui.ask_text(
                    "Langfuse base URL",
                    default=current_base_url,
                ).strip()
                or current_base_url
            )
            update = prepare_observability_update(
                config,
                enabled=True,
                public_key=public_key,
                secret_key=secret_key,
                base_url=base_url,
            )
    except Exception as exc:
        ui.print_panel(f"Observability update is invalid: {exc}", title="Setup", border_style="red")
        return True

    return apply_config_update(ui, config_dir, update, return_home_on_success=True)




PARTIAL_SETUP_RUNNERS: dict[str, Callable[..., bool]] = {
    "model": run_model_config,
    "search": run_search_config,
    "image_generation": run_image_generation_config,
    "observability": run_observability_config,
}
