"""Tests for run_command shell tool behavior."""

import asyncio
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from xagent.core.config import AgentConfig
from xagent.tools.shell_tool import run_command


def _can_scan_process_tree() -> bool:
    if os.name != "posix":
        return False
    try:
        subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


class ShellTimeoutMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_log_contains_a_bounded_command_preview(self):
        with self.assertLogs("xagent.tools.shell_tool", level="INFO") as logs:
            result = await run_command(command="printf private-4321")
        self.assertEqual(result["stdout"], "private-4321")
        self.assertIn("command=printf private-4321", str(logs.output))
        self.assertIn("return_code=0", str(logs.output))

    async def test_audit_log_redacts_common_secret_values(self):
        with self.assertLogs("xagent.tools.shell_tool", level="INFO") as logs:
            await run_command(command="printf --token super-secret")
        self.assertIn("command=printf --token <redacted>", str(logs.output))
        self.assertNotIn("super-secret", str(logs.output))

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    async def test_timeout_closes_pipeline_inherited_pipes(self):
        result = await asyncio.wait_for(run_command("sleep 8 | cat", timeout=1), timeout=4)
        self.assertEqual(result["return_code"], -1)

    @unittest.skipUnless(_can_scan_process_tree(), "process tree scanning unavailable")
    async def test_timeout_kills_detached_descendants(self):
        with tempfile.TemporaryDirectory() as root:
            marker = os.path.join(root, "survived")
            child = (
                "import os,time; os.setsid(); time.sleep(2); "
                f"open({marker!r}, 'w').write('survived')"
            )
            command = (
                f"{shlex.quote(sys.executable)} -c {shlex.quote(child)} & sleep 30"
            )
            started = time.monotonic()
            result = await asyncio.wait_for(run_command(command, timeout=0.2), timeout=3)
            elapsed = time.monotonic() - started
            self.assertEqual(result["return_code"], -1)
            self.assertLess(elapsed, 2.5)
            await asyncio.sleep(2.2)
            self.assertFalse(os.path.exists(marker))

    async def test_timeout_stderr_is_actionable(self):
        result = await run_command(command="sleep 2", timeout=1)

        self.assertEqual(result["return_code"], -1)
        self.assertIn("timed out", result["stderr"])
        self.assertIn(f"max {AgentConfig.MAX_COMMAND_TIMEOUT}", result["stderr"])
        self.assertIn("split into smaller commands", result["stderr"])

    async def test_subprocess_env_strips_host_provider_and_channel_secrets(self):
        fake_secrets = {
            "OPENAI_API_KEY": "sk-secret-openai",
            "ANTHROPIC_API_KEY": "sk-ant-secret",
            "SONIOX_API_KEY": "soniox-secret",
            "LANGFUSE_SECRET_KEY": "lf-secret",
            "WEIXIN_BOT_TOKEN": "wx-token",
            "NORMAL_TOOL_VAR": "preserved-value",
        }
        with patch.dict(os.environ, fake_secrets, clear=False):
            result = await run_command(
                command="python3 -c \"import os, json; print(json.dumps({k: os.environ.get(k) for k in ['OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'SONIOX_API_KEY', 'LANGFUSE_SECRET_KEY', 'WEIXIN_BOT_TOKEN', 'NORMAL_TOOL_VAR']}))\""
            )
        self.assertEqual(result["return_code"], 0)
        import json
        child_env = json.loads(result["stdout"])
        self.assertIsNone(child_env["OPENAI_API_KEY"])
        self.assertIsNone(child_env["ANTHROPIC_API_KEY"])
        self.assertIsNone(child_env["SONIOX_API_KEY"])
        self.assertIsNone(child_env["LANGFUSE_SECRET_KEY"])
        self.assertIsNone(child_env["WEIXIN_BOT_TOKEN"])
        self.assertEqual(child_env["NORMAL_TOOL_VAR"], "preserved-value")


if __name__ == "__main__":
    unittest.main()
