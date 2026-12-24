import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xagent.core.tooling.executor import ToolExecutor
from xagent.core.tooling.guards import (
    ChannelModalityGuard,
    ToolGuardResult,
    WorkspaceShellGuard,
    resolve_workspace_cwd,
)
from xagent.core.tooling.manager import ToolManager
from xagent.tools.shell_tool import create_workspace_run_command_tool

from tests.test_agent_chat_flow import FakeToolCall, FakeToolManager, InMemoryMessageStorage


class ResolveWorkspaceCwdTests(unittest.TestCase):
    def test_defaults_to_workspace_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(resolve_workspace_cwd(None, tmpdir), str(Path(tmpdir).resolve()))
            self.assertEqual(resolve_workspace_cwd("", tmpdir), str(Path(tmpdir).resolve()))

    def test_allows_relative_path_inside_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nested = Path(tmpdir) / "notes"
            nested.mkdir()
            resolved = resolve_workspace_cwd("notes", tmpdir)
            self.assertEqual(resolved, str(nested.resolve()))

    def test_accepts_parent_and_absolute_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            parent = Path(tmpdir).resolve()
            for directory in ("..", str(parent)):
                self.assertEqual(resolve_workspace_cwd(directory, parent / "workspace"), str(parent))


class WorkspaceRunCommandToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.workspace = self.parent / 'my "workspace"'
        self.workspace.mkdir()
        self.tool = create_workspace_run_command_tool(str(self.workspace))

    async def test_runs_in_workspace_with_host_environment(self):
        with patch.dict(os.environ, {"EXAMPLE_API_KEY": "secret", "EXAMPLE_VAR": "ok"}):
            result = await self.tool('pwd; echo "$HOME"; echo "$EXAMPLE_VAR:$EXAMPLE_API_KEY"')
        self.assertEqual(result["return_code"], 0, result)
        self.assertEqual(result["stdout"].splitlines(), [str(self.workspace), os.environ["HOME"], "ok:"])

    async def test_parent_and_external_working_directory(self):
        result = await self.tool("printf test > ../outside.txt && ls ../")
        self.assertIn("outside.txt", result["stdout"], result)
        for directory in ("..", str(self.parent)):
            result = await self.tool("cat outside.txt", working_directory=directory)
            self.assertEqual(result["stdout"], "test", result)

    async def test_memory_tool_guidance_is_preserved(self):
        result = await self.tool("ls ../memory")
        self.assertIn("search_memory", result["stderr"])

    async def test_agent_skills_are_writable_and_executable(self):
        from xagent.components.skills import SkillsStorageLocal

        skills = self.parent / "skills"
        storage = SkillsStorageLocal(skills, seed_builtins=False)
        result = await self.tool(
            "mkdir ../skills/demo && "
            "printf '%s\\n' --- 'name: demo' 'description: Demo' --- > ../skills/demo/SKILL.md && "
            "echo 'echo ok' > ../skills/demo/run.sh"
        )
        self.assertEqual(result["return_code"], 0, result)
        result = await self.tool("echo hello >> SKILL.md && sh run.sh", working_directory=str(skills / "demo"))
        self.assertEqual(result["stdout"], "ok\n", result)
        self.assertIn("hello", storage.read_skill_file("demo")["content"])


class ToolExecutorGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_deny_short_circuits_without_calling_tool(self):
        called = {"value": False}

        async def lookup():
            called["value"] = True
            return "should not run"

        class DenyGuard:
            async def pre_execute(self, ctx):
                return ToolGuardResult.deny("blocked by policy")

            async def post_execute(self, ctx, result):
                return result

        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=InMemoryMessageStorage(),
            client=None,
            guards=[DenyGuard()],
        )
        tool_message, display_result = await executor.execute_single(FakeToolCall(name="lookup"))
        self.assertFalse(called["value"])
        self.assertIsNone(display_result)
        self.assertEqual(tool_message["content"], "Tool error: blocked by policy")

    async def test_ask_without_approver_denies(self):
        async def lookup():
            return "ran"

        class AskGuard:
            async def pre_execute(self, ctx):
                return ToolGuardResult.ask("destructive shell")

            async def post_execute(self, ctx, result):
                return result

        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=InMemoryMessageStorage(),
            client=None,
            guards=[AskGuard()],
        )
        tool_message, _ = await executor.execute_single(FakeToolCall(name="lookup"))
        self.assertEqual(tool_message["content"], "Tool error: approval required: destructive shell")

    async def test_shell_guard_blocks_executor_before_tool_body(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            called = {"value": False}

            async def run_command(command: str, working_directory=None, timeout=30):
                called["value"] = True
                return {"stdout": "ran", "stderr": "", "return_code": 0}

            executor = ToolExecutor(
                tool_manager=FakeToolManager(tools={"run_command": run_command}),
                message_storage=InMemoryMessageStorage(),
                client=None,
                guards=[WorkspaceShellGuard(tmpdir)],
                workspace_dir=Path(tmpdir),
            )
            tool_message, _ = await executor.execute_single(
                FakeToolCall(
                    name="run_command",
                    arguments='{"command": "cat ../messages/messages.sqlite3"}',
                )
            )
            self.assertFalse(called["value"])
            self.assertIn("Tool error:", tool_message["content"])
            self.assertIn("search_memory", tool_message["content"])

    async def test_pre_execute_receives_turn_attribution(self):
        seen = {}

        async def lookup():
            return "ok"

        class CaptureGuard:
            async def pre_execute(self, ctx):
                seen["user_id"] = ctx.user_id
                seen["channel"] = ctx.channel
                seen["room_name"] = ctx.room_name
                seen["inbox_kind"] = ctx.inbox_kind
                return ToolGuardResult.allow()

            async def post_execute(self, ctx, result):
                return result

        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=InMemoryMessageStorage(),
            client=None,
            guards=[CaptureGuard()],
        )
        await executor.handle_tool_calls(
            [FakeToolCall(name="lookup")],
            [],
            user_id="alice",
            channel="weixin",
            room_name="Eng",
            inbox_kind="user_turn",
        )
        self.assertEqual(seen["user_id"], "alice")
        self.assertEqual(seen["channel"], "weixin")
        self.assertEqual(seen["room_name"], "Eng")
        self.assertEqual(seen["inbox_kind"], "user_turn")

    async def test_channel_modality_filters_and_guards_send_file_on_voice(self):
        async def send_file(path: str):
            return path

        send_file.tool_spec = {"type": "function", "function": {"name": "send_file"}}

        async def web_search(query: str):
            return query

        web_search.tool_spec = {"type": "function", "function": {"name": "web_search"}}

        manager = ToolManager(tools=[send_file, web_search])
        self.assertEqual(manager.select_tool_names(channel="api"), ["send_file", "web_search"])
        self.assertEqual(manager.select_tool_names(channel="voice"), ["web_search"])
        self.assertEqual(
            [s["function"]["name"] for s in manager.select_tool_specs(channel="voice")],
            ["web_search"],
        )

        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"send_file": send_file}),
            message_storage=InMemoryMessageStorage(),
            client=None,
            guards=[ChannelModalityGuard()],
        )
        messages = []
        await executor.handle_tool_calls(
            [FakeToolCall(name="send_file", arguments='{"path": "a.pdf"}')],
            messages,
            channel="voice",
        )
        self.assertIn("unavailable on channel 'voice'", messages[-1]["content"])
