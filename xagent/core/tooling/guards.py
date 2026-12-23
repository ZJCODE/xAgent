"""Tool execution guards: policy runs around tool bodies, not inside them."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from ..config import AgentConfig


class ToolDecision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class ToolCallContext:
    name: str
    args: dict
    workspace_dir: Optional[Path] = None
    user_id: str = ""
    channel: Optional[str] = None
    room_name: Optional[str] = None
    inbox_kind: str = ""


@dataclass(frozen=True)
class ToolGuardResult:
    decision: ToolDecision
    reason: str = ""

    @classmethod
    def allow(cls) -> "ToolGuardResult":
        return cls(ToolDecision.ALLOW)

    @classmethod
    def deny(cls, reason: str) -> "ToolGuardResult":
        return cls(ToolDecision.DENY, reason=reason)

    @classmethod
    def ask(cls, reason: str) -> "ToolGuardResult":
        return cls(ToolDecision.ASK, reason=reason)


class WorkspaceEscapeError(ValueError):
    """Raised when a shell cwd would leave the allowed directories."""


def resolve_workspace_cwd(
    working_directory: Optional[str],
    workspace_root: str | Path,
    *, allow_outside: bool = False,
) -> str:
    """Resolve a cwd relative to the workspace, enforcing its configured boundary."""
    root = Path(workspace_root).expanduser().resolve()
    if not working_directory or not str(working_directory).strip():
        return str(root)
    candidate = Path(working_directory).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if allow_outside or resolved.is_relative_to(root):
        return str(resolved)
    skills = AgentConfig.shell_skills_dir(root)
    if skills and resolved.is_relative_to(skills):
        return str(resolved)
    raise WorkspaceEscapeError(
        f"working_directory {str(resolved)!r} is outside the agent workspace and skills directories"
    )


def memory_command_hint(command: str, cwd: str, workspace: Path) -> str:
    """Redirect direct storage probes. This routing guard is not an OS sandbox."""
    import os
    import re
    import shlex

    root = workspace.parent
    protected = [root / name for name in (
        AgentConfig.MEMORY_DIRNAME, AgentConfig.MESSAGE_DIRNAME, AgentConfig.MESSAGE_DB_FILENAME,
        "journal", AgentConfig.WORKING_CONTEXT_FILENAME,
    )]
    hint = ("Use search_memory for recall or read_memory for a ref or diary:recent. "
            "Storage maintenance belongs in the operator CLI.")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        at_agent_root = False
        name_filter = False
        for word in lexer:
            if word in (";", "&&", "||", "|", "&"):
                at_agent_root = name_filter = False
                continue
            # Listing the parent is not a memory lookup. Only redirect explicit
            # storage searches such as find .. -name '*memor*'.
            if at_agent_root and name_filter and re.search(r"memor|journal|messages", word, re.I):
                return hint
            name_filter = word in ("-name", "-iname", "-path", "-ipath", "-g", "--glob")
            if not word or ("/" not in word and not word.startswith(".")):
                continue
            value = os.path.expandvars(word.partition("=")[2] if word.startswith("--") and "=" in word else word)
            candidate = Path(value).expanduser()
            path = (Path(cwd) / candidate).resolve()
            if any(path.is_relative_to(item) for item in protected):
                return hint
            if path.parent == root and re.search(r"(?:memor|journal|messages)", path.name, re.I):
                return hint
            if path == root:
                at_agent_root = True
    except (ValueError, OSError, RuntimeError):
        pass
    # Direct paths embedded in script fragments or shell expressions.
    text = command.replace("'", "").replace('"', "")
    if re.search(r"(?:" + re.escape(str(root)) + r"|\.xagent/agents/[^/\s]+)/[.*]*(?:memor|journal|messages)", text):
        return hint
    if re.search(r"\bxagent\s+(?:memory|messages)\b", command):
        return hint
    return ""


class WorkspaceShellGuard:
    """Validate the requested cwd before the shell launcher enforces file access."""

    TOOL_NAME = "run_command"

    def __init__(self, workspace_dir: str | Path, *, allow_outside: bool = False) -> None:
        self.allow_outside = allow_outside
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()

    async def pre_execute(self, ctx: ToolCallContext) -> ToolGuardResult:
        if ctx.name != self.TOOL_NAME:
            return ToolGuardResult.allow()
        working_directory = ctx.args.get("working_directory")
        try:
            cwd = resolve_workspace_cwd(working_directory, self.workspace_dir, allow_outside=self.allow_outside)
            command = ctx.args.get("command")
            if isinstance(command, str):
                hint = memory_command_hint(command, cwd, self.workspace_dir)
                if hint:
                    return ToolGuardResult.deny(hint)
        except WorkspaceEscapeError as exc:
            return ToolGuardResult.deny(str(exc))
        return ToolGuardResult.allow()

    async def post_execute(self, ctx: ToolCallContext, result: Any) -> Any:
        return result


class ChannelModalityGuard:
    """Block tools that cannot physically operate on the current channel."""

    async def pre_execute(self, ctx: ToolCallContext) -> ToolGuardResult:
        from .manager import CHANNEL_INCOMPATIBLE_TOOLS

        channel_key = (ctx.channel or "").strip().lower()
        excluded = CHANNEL_INCOMPATIBLE_TOOLS.get(channel_key, frozenset())
        if ctx.name in excluded:
            return ToolGuardResult.deny(
                f"{ctx.name} is unavailable on channel {channel_key!r}"
            )
        return ToolGuardResult.allow()

    async def post_execute(self, ctx: ToolCallContext, result: Any) -> Any:
        return result
