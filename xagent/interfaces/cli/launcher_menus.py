"""Data-driven menu specifications for the interactive launcher."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .terminal_ui import MenuOption


@dataclass(frozen=True)
class MenuRow:
    key: str
    title: str
    description: str


def menu_options(
    rows: Sequence[MenuRow],
    *,
    disabled_keys: frozenset[str] | None = None,
) -> list[MenuOption]:
    disabled = disabled_keys or frozenset()
    return [
        MenuOption(row.key, row.title, row.description, disabled=row.key in disabled)
        for row in rows
    ]


MAIN_LAUNCHER_ROWS: tuple[MenuRow, ...] = (
    MenuRow("agent", "Agents", "Create, switch, or inspect managed agents."),
    MenuRow(
        "runtime",
        "Runtime",
        "Start, stop, or inspect the Agent; other channels connect on demand.",
    ),
    MenuRow(
        "channel",
        "Channel",
        "Open chat; connect, disconnect, or configure individual channels.",
    ),
    MenuRow("web", "Web UI", "Manage the browser web client."),
    MenuRow(
        "inspect",
        "Inspect",
        "Read config, identity, memory, and message state.",
    ),
    MenuRow(
        "help",
        "Help",
        "Learn the common xAgent commands and when to use them.",
    ),
    MenuRow("exit", "Exit", "Close the launcher."),
)

SETUP_MENU_ROW = MenuRow(
    "setup",
    "Setup",
    "Review and update your current setup.",
)

SETUP_MENU_ROW_INITIAL = MenuRow(
    "setup",
    "Setup",
    "Create config, identity, workspace, memory, and tasks.",
)

INSPECT_TOP_LEVEL_ROWS: tuple[MenuRow, ...] = (
    MenuRow("config", "Config", "Inspect config.yaml."),
    MenuRow("identity", "Identity", "Inspect identity.md."),
    MenuRow("memory", "Memory", "Inspect long-term memory files."),
    MenuRow("message", "Message", "Inspect stored conversation messages."),
    MenuRow("skills", "Skills", "Inspect Agent Skills packages."),
    MenuRow("tasks", "Tasks", "Inspect scheduled task files."),
    MenuRow("back", "Back", "Return to the main launcher."),
)

INSPECT_CONFIG_ROWS: tuple[MenuRow, ...] = (
    MenuRow("show", "Show", "Print config.yaml."),
    MenuRow("validate", "Validate", "Parse and validate config.yaml."),
    MenuRow("path", "Path", "Print the config file path."),
    MenuRow("back", "Back", "Return to Inspect."),
)

INSPECT_IDENTITY_ROWS: tuple[MenuRow, ...] = (
    MenuRow("show", "Show", "Print identity.md."),
    MenuRow("path", "Path", "Print the identity file path."),
    MenuRow("back", "Back", "Return to Inspect."),
)

INSPECT_MEMORY_ROWS: tuple[MenuRow, ...] = (
    MenuRow("stats", "Stats", "Show memory file counts and bytes."),
    MenuRow("list", "List", "Choose how many recent daily journal days to print."),
    MenuRow("search", "Search", "Search memory markdown files."),
    MenuRow("back", "Back", "Return to Inspect."),
)

INSPECT_MESSAGE_ROWS: tuple[MenuRow, ...] = (
    MenuRow("stats", "Stats", "Show message stream storage stats."),
    MenuRow("list", "List", "Choose how many recent stored messages to print."),
    MenuRow("back", "Back", "Return to Inspect."),
)

INSPECT_SKILLS_ROWS: tuple[MenuRow, ...] = (
    MenuRow("summary", "Summary", "Show skill counts and validation totals."),
    MenuRow("list", "List", "List skill packages."),
    MenuRow("search", "Search", "Search skill files."),
    MenuRow("validate", "Validate", "Validate all skills."),
    MenuRow("back", "Back", "Return to Inspect."),
)

INSPECT_TASKS_ROWS: tuple[MenuRow, ...] = (
    MenuRow("summary", "Summary", "Show scheduled task counts."),
    MenuRow("scheduled", "Scheduled", "List active and paused tasks."),
    MenuRow("attention", "Needs attention", "List failed tasks."),
    MenuRow("archive", "Archive", "List completed tasks."),
    MenuRow("all", "All", "List every task lifecycle state."),
    MenuRow("back", "Back", "Return to Inspect."),
)

AGENT_MENU_ROWS: tuple[MenuRow, ...] = (
    MenuRow("create", "Create Agent", "Create a new managed agent."),
    MenuRow("switch", "Switch Agent", "Choose the active agent."),
    MenuRow("list", "List Agents", "Show registered agents."),
    MenuRow("delete", "Delete Agent", "Delete an agent and all of its local data."),
    MenuRow("back", "Back", "Return to the main launcher."),
)

PARTIAL_UPDATE_ROWS: tuple[MenuRow, ...] = (
    MenuRow("model", "Model", "Update the main model provider, model, API key, or custom endpoint."),
    MenuRow("search", "Search", "Change provider-native web search."),
    MenuRow("image_generation", "Image", "Enable or update image generation provider settings."),
    MenuRow("observability", "Observability", ""),
    MenuRow("voice", "Voice", "Configure shared Soniox voice and interruption preferences."),
    MenuRow("back", "Back", "Return to Setup. Agent controls live under Runtime."),
)

VOICE_RESETUP_ROWS: tuple[MenuRow, ...] = (
    MenuRow("api_key", "Configure Voice", "Set the Soniox API key; other settings keep their defaults."),
    MenuRow("voice", "Speaking voice", "Choose the voice used for spoken replies."),
    MenuRow("interruptions", "Allow interruptions", "Enable or disable interruption during replies."),
    MenuRow("disable", "Disable", ""),
    MenuRow("back", "Back", "Return to Voice."),
)

OBSERVABILITY_RESETUP_ROWS: tuple[MenuRow, ...] = (
    MenuRow("enable", "Enable / Update", "Enable Langfuse and update its credentials."),
    MenuRow("disable", "Disable", ""),
    MenuRow("back", "Back", "Return to Edit Setup."),
)

WEB_CLIENT_STATIC_ROWS: tuple[MenuRow, ...] = (
    MenuRow("stop", "Stop", "Stop the web client."),
    MenuRow("logs", "Logs", "View and follow the latest log output in real time."),
    MenuRow("back", "Back", "Return to the main launcher."),
)