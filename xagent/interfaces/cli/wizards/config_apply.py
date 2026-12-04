"""Confirm-and-save config updates from launcher edit-setup wizards."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from rich.text import Text  # type: ignore[import-not-found]

from ....core.providers import normalize_provider_name
from ....tools.search_tool import is_placeholder_api_key
from ..config_editor import ConfigUpdate, write_config
from ..terminal_ui import ReturnToLauncherHome, TerminalUI


def feature_api_key_available(config: dict[str, Any], section: str, provider: str) -> bool:
    feature = config.get(section)
    if isinstance(feature, dict):
        feature_provider = normalize_provider_name(feature.get("provider"))
        configured_key = str(feature.get("api_key") or "").strip()
        if (
            feature_provider == normalize_provider_name(provider)
            and configured_key
            and not is_placeholder_api_key(configured_key)
        ):
            return True

    provider_cfg = config.get("provider")
    if isinstance(provider_cfg, dict) and normalize_provider_name(provider_cfg.get("name")) == normalize_provider_name(provider):
        provider_key = str(provider_cfg.get("api_key") or "").strip()
        if provider_key and not is_placeholder_api_key(provider_key):
            return True

    return False


def config_update_content(update: ConfigUpdate) -> Text:
    content = Text()
    content.append("Apply these changes?\n\n")
    if not update.changes:
        content.append("No config values will change.\n")
        return content
    for change in update.changes:
        content.append(f"{change.path}\n", style="bold")
        content.append(f"  {change.before} -> {change.after}\n")
    return content


def apply_config_update(
    ui: TerminalUI,
    config_dir: Path,
    update: ConfigUpdate,
    *,
    return_home_on_success: bool = False,
) -> bool:
    if not update.changes:
        ui.print_panel("No config values changed.", title="Setup")
        return False
    ui.print_panel(config_update_content(update), title="Config Preview")
    if ui.confirm("Apply changes?", default=True) is not True:
        ui.print_panel("Config was not changed.", title="Setup")
        return False
    try:
        write_config(config_dir, update.data)
    except Exception as exc:
        ui.print_panel(f"Config save failed: {exc}", title="Setup", border_style="red")
        return False
    ui.print_panel("Config saved. Validation passed.", title="Setup", border_style="green")
    if return_home_on_success:
        raise ReturnToLauncherHome()
    return True


def required_feature_api_key(ui: TerminalUI, *, provider: str, feature: str) -> Optional[str]:
    subtitle = f"xAgent stores a separate API key for {provider.title()} {feature} in config."
    if feature.lower().startswith("voice "):
        subtitle = f"{provider.title()} {feature} needs its own API key for the current model provider."
    value = ui.ask_text(
        f"{provider.title()} API key",
        secret=True,
        subtitle=subtitle,
    ).strip()
    if not value:
        ui.print_panel("API key is required for this change.", title="Setup")
        return None
    return value