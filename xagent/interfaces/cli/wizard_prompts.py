"""Shared stdin and TerminalUI prompt helpers for setup and launcher wizards."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Callable, Optional

from .terminal_ui import MenuOption, TerminalUI


def prompt_text(
    prompt: str,
    *,
    default: Optional[str] = None,
    input_func: Callable[[str], str] = input,
) -> str:
    suffix = f" [{default}]" if default else ""
    value = input_func(f"{prompt}{suffix}: ").strip()
    if not value and default is not None:
        return default
    return value


def prompt_yes_no(
    prompt: str,
    *,
    default: bool = False,
    input_func: Callable[[str], str] = input,
) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    while True:
        value = input_func(f"{prompt}{suffix}: ").strip().lower()
        if not value:
            return default
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        print("Please answer y or n.")


def select_option(
    title: str,
    options: Sequence[str],
    *,
    default_index: int = 0,
    input_func: Callable[[str], str] = input,
) -> str:
    print(f"\n{title}")
    for index, option in enumerate(options, 1):
        print(f"  {index}. {option}")

    while True:
        raw_choice = input_func("Choose an option number: ").strip()
        if not raw_choice:
            return options[default_index]
        if raw_choice.isdigit():
            choice = int(raw_choice)
            if 1 <= choice <= len(options):
                return options[choice - 1]
        print(f"Please enter a number from 1 to {len(options)}.")


def terminal_prompt_text(ui: TerminalUI, prompt: str, *, default: Optional[str] = None) -> str:
    return ui.ask_text(prompt, default=default)


def terminal_prompt_yes_no(ui: TerminalUI, prompt: str, *, default: bool = False) -> bool:
    result = ui.confirm(prompt, default=default)
    if result is None:
        raise KeyboardInterrupt()
    return result


def prompt_positive_int_terminal_ui(
    ui: TerminalUI,
    *,
    label: str,
    subtitle: str,
    choices: Sequence[int],
    default: int,
    option_description: Callable[[int], str],
    default_index: int = 0,
) -> Optional[int]:
    """Pick a preset positive integer or enter a custom value."""
    options = [
        MenuOption(str(value), str(value), option_description(value))
        for value in choices
    ] + [MenuOption("custom", "Custom", "Enter a custom number.")]

    choice = ui.select(label=label, subtitle=subtitle, options=options, default_index=default_index)
    if choice is None:
        return None
    if choice.key != "custom":
        return int(choice.key)

    while True:
        raw_value = ui.ask_text(
            label,
            default=str(default),
            subtitle="Enter a positive whole number.",
        ).strip()
        if raw_value.isdigit() and int(raw_value) > 0:
            return int(raw_value)
        ui.print_panel("Please enter a positive whole number.", title="Input Required")