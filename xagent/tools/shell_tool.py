import asyncio
import functools
from copy import deepcopy
import logging
import os
import re
import signal
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional

from xagent.core.config import AgentConfig
from xagent.core.tooling.guards import WorkspaceEscapeError, memory_command_hint, resolve_workspace_cwd
from xagent.utils.tool_decorator import function_tool
from .workspace_sandbox import SandboxUnavailable, sandbox_command

logger = logging.getLogger(__name__)

_AUDIT_COMMAND_LIMIT = 240
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password|passwd|authorization)\b\s*(?:=|:)\s*)([^\s]+)"
)
_SECRET_FLAG = re.compile(
    r"(?i)(--(?:api[-_]?key|token|secret|password|passwd)(?:=|\s+))([^\s]+)"
)

_SECRET_ENV_SUFFIXES = (
    "_API_KEY",
    "_SECRET_KEY",
    "_ACCESS_TOKEN",
    "_AUTH_TOKEN",
    "_BOT_TOKEN",
)
_SECRET_ENV_PREFIXES = (
    "LANGFUSE_",
    "WEIXIN_",
    "XAGENT_SECRET",
    "XAGENT_TOKEN",
    "XAGENT_API_KEY",
)


def _build_subprocess_env() -> Dict[str, str]:
    """Copy process env while stripping host provider and channel credentials."""
    sanitized: Dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper.endswith(_SECRET_ENV_SUFFIXES):
            continue
        if upper.startswith(_SECRET_ENV_PREFIXES) and any(
            token in upper for token in ("KEY", "SECRET", "TOKEN", "PASSWORD")
        ):
            continue
        sanitized[key] = value
    return sanitized


def _truncate(text: str, max_size: int) -> str:
    """Truncate text to max_size bytes, append marker if truncated."""
    if len(text.encode("utf-8", errors="replace")) <= max_size:
        return text
    truncated = text.encode("utf-8", errors="replace")[:max_size].decode(
        "utf-8", errors="ignore"
    )
    return truncated + "\n[truncated]"


def _audit_command(command: str) -> str:
    """Return a bounded command preview with common secret values redacted."""
    preview = _truncate(" ".join(str(command).split()), _AUDIT_COMMAND_LIMIT)
    preview = _SECRET_ASSIGNMENT.sub(r"\1<redacted>", preview)
    preview = _SECRET_FLAG.sub(r"\1<redacted>", preview)
    return preview


async def _process_tree_pids(root_pid: int) -> set[int]:
    """Best-effort descendant discovery for processes that changed session."""
    if os.name != "posix":
        return {root_pid}
    try:
        probe = await asyncio.create_subprocess_exec(
            "ps", "-axo", "pid=,ppid=",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        raw, _ = await asyncio.wait_for(probe.communicate(), timeout=0.5)
    except (OSError, asyncio.TimeoutError):
        return {root_pid}
    children: dict[int, list[int]] = {}
    for line in raw.decode("ascii", errors="ignore").splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, parent = (int(fields[0]), int(fields[1]))
        except ValueError:
            continue
        children.setdefault(parent, []).append(pid)
    found = {root_pid}
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


async def _terminate_process_tree(process) -> None:
    """Stop the shell and descendants without waiting on inherited pipes."""
    pids = await _process_tree_pids(process.pid)
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for pid in pids:
            if pid == process.pid:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    elif process.returncode is None:
        process.kill()

    # Closing the transports releases pipes inherited by a detached child.
    for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
        transport = getattr(stream, "_transport", None)
        if transport is not None:
            transport.close()
    try:
        await asyncio.wait_for(process.wait(), timeout=1.0)
    except asyncio.TimeoutError:
        logger.error("[SHELL AUDIT] Process cleanup exceeded 1s pid=%s", process.pid)


@function_tool(
    name="run_command",
    description="Run a local shell command and return stdout, stderr and exit code.",
    param_descriptions={
        "working_directory": "Directory within the workspace. Defaults to its root.",
        "timeout": "Seconds, 1–300. Default 30.",
    },
)
async def run_command(
    command: str,
    working_directory: Optional[str] = None,
    timeout: int = 30,
) -> dict:
    """Execute a shell command and return stdout, stderr, and return code."""
    return await _run_shell_command(
        command=command,
        working_directory=working_directory,
        timeout=timeout,
    )


def create_workspace_run_command_tool(default_working_directory: str, *, allow_outside: bool = False):
    """Create a run_command tool whose default cwd is the agent workspace."""
    if not default_working_directory:
        raise ValueError("A dedicated workspace is required")
    default_working_directory = str(Path(default_working_directory).expanduser().absolute())
    allow_outside = allow_outside is True

    @functools.wraps(run_command)
    async def workspace_run_command(
        command: str,
        working_directory: Optional[str] = None,
        timeout: int = 30,
    ) -> dict:
        return await _run_shell_command(
            command=command,
            working_directory=working_directory or default_working_directory,
            timeout=timeout,
            workspace_root=default_working_directory,
            allow_outside=allow_outside,
        )

    workspace_run_command.tool_spec = deepcopy(run_command.tool_spec)
    spec = workspace_run_command.tool_spec.get("function", workspace_run_command.tool_spec)
    if allow_outside:
        spec["parameters"]["properties"]["working_directory"]["description"] = (
            "Local directory. Defaults to the workspace. Absolute paths may be outside it."
        )
    else:
        spec["description"] += " Sandboxed with network access. Use $TMPDIR for per-command temporary files."
        if AgentConfig.shell_skills_dir(Path(default_working_directory).resolve()):
            spec["description"] += " Read and write workspace files and your own skills in ../skills/."
            spec["parameters"]["properties"]["working_directory"]["description"] = (
                "Directory in workspace/ (default) or ../skills/. Relative paths start at workspace/."
            )
    workspace_run_command.__name__ = run_command.__name__
    return workspace_run_command


async def _run_shell_command(
    command: str,
    working_directory: Optional[str] = None,
    timeout: int = 30,
    workspace_root: Optional[str] = None,
    allow_outside: bool = False,
) -> dict:
    """Execute a shell command and return stdout, stderr, and return code."""
    if not command or not command.strip():
        return {"stdout": "", "stderr": "Empty command", "return_code": -1}

    timeout = max(1, min(timeout, AgentConfig.MAX_COMMAND_TIMEOUT))
    max_output = AgentConfig.MAX_COMMAND_OUTPUT_SIZE
    cwd = working_directory
    if workspace_root:
        try:
            cwd = resolve_workspace_cwd(working_directory, workspace_root, allow_outside=allow_outside)
            hint = memory_command_hint(command, cwd, Path(workspace_root).expanduser().resolve())
            if hint:
                return {"stdout": "", "stderr": hint, "return_code": -1}
        except WorkspaceEscapeError as exc:
            return {
                "stdout": "",
                "stderr": str(exc),
                "return_code": -1,
            }

    logger.info("[SHELL AUDIT] Starting command, timeout=%ds, command=%s", timeout, _audit_command(command))
    process = None
    communicate_task = None
    scratch = None
    try:
        if workspace_root and not allow_outside:
            args, env = sandbox_command(Path(workspace_root), cwd, command)
            if sys.platform == "darwin":
                # Seatbelt cannot remount /tmp. Keep temporary files in the workspace.
                scratch = tempfile.TemporaryDirectory(dir=env["HOME"], prefix=".tmp-", ignore_cleanup_errors=True)
                env["TMPDIR"] = scratch.name
            launch = asyncio.create_subprocess_exec
        else:
            args, env = [command], _build_subprocess_env()
            launch = asyncio.create_subprocess_shell
        process = await launch(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=os.name == "posix",
        )
        communicate_task = asyncio.create_task(process.communicate())
        done, _ = await asyncio.wait(
            {communicate_task}, timeout=timeout,
        )
        if not done:
            raise asyncio.TimeoutError
        stdout_bytes, stderr_bytes = communicate_task.result()

        stdout = _truncate(stdout_bytes.decode("utf-8", errors="replace"), max_output)
        stderr = _truncate(stderr_bytes.decode("utf-8", errors="replace"), max_output)

        logger.info(
            "[SHELL AUDIT] Command finished: return_code=%s | stdout_len=%d | stderr_len=%d",
            process.returncode, len(stdout), len(stderr),
        )

        return {
            "stdout": stdout,
            "stderr": stderr,
            "return_code": process.returncode,
        }

    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if communicate_task is not None and not communicate_task.done():
            communicate_task.cancel()
        # Shell pipelines can outlive the shell and hold both output pipes open.
        if process is not None:
            await _terminate_process_tree(process)
        if communicate_task is not None:
            await asyncio.gather(communicate_task, return_exceptions=True)
        if isinstance(exc, asyncio.CancelledError):
            raise
        logger.warning("[SHELL AUDIT] Command timed out after %ds", timeout)
        return {
            "stdout": "",
            "stderr": (
                f"Command timed out after {timeout}s. "
                f"Retry with higher timeout (max {AgentConfig.MAX_COMMAND_TIMEOUT}) "
                "if still progressing; otherwise split into smaller commands."
            ),
            "return_code": -1,
        }
    except SandboxUnavailable as exc:
        return {"stdout": "", "stderr": str(exc), "return_code": -1}
    except Exception as e:
        logger.error("Command execution error: %s", type(e).__name__)
        return {
            "stdout": "",
            "stderr": str(e),
            "return_code": -1,
        }
    finally:
        if scratch is not None:
            scratch.cleanup()
