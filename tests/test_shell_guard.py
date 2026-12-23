import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

from xagent.core.tooling.executor import ToolExecutor
from xagent.core.tooling.guards import (
    ChannelModalityGuard,
    ToolCallContext,
    ToolDecision,
    ToolGuardResult,
    WorkspaceEscapeError,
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

    def test_rejects_parent_escape(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(WorkspaceEscapeError):
                resolve_workspace_cwd("..", tmpdir)

    def test_rejects_absolute_path_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(WorkspaceEscapeError):
                resolve_workspace_cwd("/tmp", tmpdir)


class WorkspaceShellGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_allows_non_shell_tools(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            guard = WorkspaceShellGuard(tmpdir)
            result = await guard.pre_execute(
                ToolCallContext(name="web_search", args={"query": "hi"}, workspace_dir=Path(tmpdir))
            )
            self.assertEqual(result.decision, ToolDecision.ALLOW)

    async def test_denies_escaped_shell_cwd(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            guard = WorkspaceShellGuard(tmpdir)
            result = await guard.pre_execute(
                ToolCallContext(
                    name="run_command",
                    args={"command": "pwd", "working_directory": "/tmp"},
                    workspace_dir=Path(tmpdir),
                )
            )
            self.assertEqual(result.decision, ToolDecision.DENY)
            self.assertIn("outside the agent workspace", result.reason)


class WorkspaceRunCommandToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_workspace_tool_rejects_escaped_cwd(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_workspace_run_command_tool(tmpdir)
            result = await tool(command="pwd", working_directory="/tmp")
            self.assertEqual(result["return_code"], -1)
            self.assertIn("outside the agent workspace", result["stderr"])

    async def test_workspace_tool_runs_inside_workspace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "hello.txt"
            marker.write_text("ok", encoding="utf-8")
            tool = create_workspace_run_command_tool(tmpdir)
            from xagent.tools.workspace_sandbox import sandbox_available
            result = await tool(command="cat hello.txt")
            if not sandbox_available(Path(tmpdir)):
                self.assertNotEqual(result["return_code"], 0)
                self.assertFalse(result["stdout"])
                return
            self.assertEqual(result["return_code"], 0)
            self.assertEqual(result["stdout"].strip(), "ok")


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
                    arguments='{"command": "pwd", "working_directory": "/tmp"}',
                )
            )
            self.assertFalse(called["value"])
            self.assertIn("Tool error:", tool_message["content"])
            self.assertIn("outside the agent workspace", tool_message["content"])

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


class WorkspaceIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve()
        self.root = self.parent / 'my "workspace"'
        self.root.mkdir()
        self.outside = self.parent / "private.txt"
        self.outside.write_text("private-marker")
        self.tool = create_workspace_run_command_tool(str(self.root))

    async def test_agent_skills_are_writable_and_executable(self):
        from xagent.components.skills import SkillsStorageLocal
        from xagent.tools.workspace_sandbox import sandbox_available

        workspace = self.parent / "workspace"
        workspace.mkdir()
        skills = self.parent / "skills"
        storage = SkillsStorageLocal(skills, seed_builtins=False)
        tool = create_workspace_run_command_tool(str(workspace))
        guard = WorkspaceShellGuard(workspace)
        self.assertIn("../skills/", tool.tool_spec["function"]["description"])
        decision = await guard.pre_execute(ToolCallContext("run_command", {"working_directory": "../skills"}))
        self.assertEqual(decision.decision, ToolDecision.ALLOW)
        (skills / "outside").symlink_to(self.parent)
        for path in ("../skills/outside", "../skills/..", "../other/skills"):
            with self.assertRaises(WorkspaceEscapeError):
                resolve_workspace_cwd(path, workspace)
        if not sandbox_available(workspace):
            self.skipTest("OS sandbox unavailable on this host")
        result = await tool(
            "mkdir ../skills/demo && "
            "printf '%s\\n' --- 'name: demo' 'description: Demo' --- > ../skills/demo/SKILL.md && "
            "echo 'echo ok' > ../skills/demo/run.sh"
        )
        self.assertEqual(result["return_code"], 0, result)
        result = await tool("echo hello >> SKILL.md && sh run.sh", working_directory=str(skills / "demo"))
        self.assertEqual(result["stdout"], "ok\n", result)
        self.assertIn("hello", storage.read_skill_file("demo")["content"])
        for cmd in ("cat ../private.txt", "echo changed > outside/private.txt", "touch ../added"):
            result = await tool(cmd, working_directory="../skills")
            self.assertNotEqual(result["return_code"], 0, result)
        self.assertEqual(self.outside.read_text(), "private-marker")
        self.assertFalse((self.parent / "added").exists())

    def test_linux_binds_only_real_agent_skills(self):
        from unittest.mock import patch
        from xagent.tools.workspace_sandbox import sandbox_command

        workspace = self.parent / "workspace"
        workspace.mkdir()
        skills = self.parent / "skills"
        skills.mkdir()
        with patch("xagent.tools.workspace_sandbox.sys.platform", "linux"), patch("os.access", return_value=True):
            args, _ = sandbox_command(workspace, str(workspace), "true")
            self.assertEqual([args[i+1] for i, arg in enumerate(args) if arg == "--bind"],
                             [str(workspace), str(skills)])
            skills.rmdir()
            skills.symlink_to(self.parent)
            args, _ = sandbox_command(workspace, str(workspace), "true")
            self.assertEqual(args.count("--bind"), 1)
            with self.assertRaises(WorkspaceEscapeError):
                resolve_workspace_cwd("../skills", workspace)

    async def test_os_boundary(self):
        from xagent.tools.workspace_sandbox import sandbox_available
        if not sandbox_available(self.root):
            self.skipTest("OS sandbox unavailable on this host")
        (self.root / "link").symlink_to(self.outside)
        result = await self.tool("printf local > hello && cat hello && /bin/sh -c 'cat hello'")
        self.assertEqual(result["stdout"], "locallocal", result)
        if Path("/Library/Developer/CommandLineTools/usr/bin/python3").exists() or Path("/usr/bin/bwrap").exists():
            python = await self.tool("python3 -c 'print(42)'")
            self.assertEqual(python["stdout"], "42\n", python)
            python = await self.tool("""python3 -c 'print(open("../private.txt").read())'""")
            self.assertNotEqual(python["return_code"], 0)
            self.assertNotIn("private-marker", python["stdout"])
        for cmd in ("cat ../private.txt", f'cat "{self.outside}"', "cat link",
                    "/bin/sh -c 'cat ../private.txt'", "echo changed > link",
                    "echo changed > ../private.txt", "touch ../added", "rm ../private.txt"):
            with self.subTest(cmd=cmd):
                result = await self.tool(cmd)
                self.assertNotEqual(result["return_code"], 0, result)
                self.assertNotIn("private-marker", result["stdout"])
                self.assertEqual(self.outside.read_text(), "private-marker")
                self.assertFalse((self.parent / "added").exists())

    async def test_sandbox_network_with_workspace_only_files(self):
        from xagent.tools.workspace_sandbox import sandbox_available
        if not sandbox_available(self.root):
            self.skipTest("OS sandbox unavailable on this host")

        def respond(reader, writer):
            writer.write(b"weather")
            writer.close()

        server = await asyncio.start_server(respond, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            (self.root / "weather.py").write_text(
                "import socket, ssl\n"
                "from pathlib import Path\n"
                "try:\n"
                "    Path('../private.txt').read_bytes()\n"
                "except (FileNotFoundError, PermissionError):\n"
                "    pass\n"
                "else:\n"
                "    raise AssertionError('Read outside workspace')\n"
                "assert ssl.create_default_context().get_ca_certs()\n"
                f"with socket.create_connection(('localhost', {port}), timeout=5) as conn:\n"
                "    Path('forecast').write_bytes(conn.makefile('rb').read())\n"
            )
            result = await self.tool("python3 weather.py && cat forecast")
        self.assertEqual(result["return_code"], 0, result)
        self.assertEqual(result["stdout"], "weather")
        self.assertIn("network access", self.tool.tool_spec["function"]["description"])

    async def test_listing_parent_obeys_filesystem_permissions(self):
        from xagent.tools.workspace_sandbox import sandbox_available
        host = create_workspace_run_command_tool(str(self.root), allow_outside=True)
        result = await host("ls ../")
        self.assertIn("private.txt", result["stdout"], result)
        if not sandbox_available(self.root):
            self.skipTest("OS sandbox unavailable on this host")
        result = await self.tool("ls ../; echo done")
        self.assertNotIn("search_memory", result["stderr"])
        self.assertNotIn("private.txt", result["stdout"])
        self.assertIn("done", result["stdout"], result)
        result = await self.tool("ls ../memory")
        self.assertIn("search_memory", result["stderr"])

    async def test_host_mode_allows_external_directory(self):
        tool = create_workspace_run_command_tool(str(self.root), allow_outside=True)
        result = await tool("cat private.txt", working_directory="..")
        self.assertEqual(result["stdout"], "private-marker", result)
        guard = WorkspaceShellGuard(self.root, allow_outside=True)
        decision = await guard.pre_execute(ToolCallContext("run_command", {"working_directory": ".."}))
        self.assertEqual(decision.decision, ToolDecision.ALLOW)

    async def test_missing_sandbox_never_falls_back(self):
        from unittest.mock import patch
        with patch("xagent.tools.workspace_sandbox.sys.platform", "unsupported"):
            result = await self.tool("touch ran")
        self.assertIn("disabled", result["stderr"])
        self.assertFalse((self.root / "ran").exists())

    def test_linux_uses_only_explicit_mounts(self):
        from unittest.mock import patch
        from xagent.tools.workspace_sandbox import sandbox_command
        with (patch("xagent.tools.workspace_sandbox.sys.platform", "linux"),
              patch("os.access", return_value=True), patch.object(Path, "exists", return_value=True)):
            args, env = sandbox_command(self.root, str(self.root), "true")
        self.assertEqual(args[0], "/usr/bin/bwrap")
        self.assertLess(args.index("--unshare-all"), args.index("--share-net"))
        readonly = {args[i + 1] for i, arg in enumerate(args) if arg == "--ro-bind"}
        self.assertIn("/etc/hosts", readonly)
        self.assertIn("/etc/resolv.conf", readonly)
        self.assertIn("/etc/ssl/certs", readonly)
        self.assertTrue(readonly.isdisjoint({"/", "/etc", "/etc/ssl", "/etc/ssl/private", "/home"}))
        self.assertEqual(args[args.index("--remount-ro") + 1], "/")
        self.assertEqual(args.count("--bind"), 1)
        self.assertEqual(args[args.index("--bind") + 1], str(self.root))
        self.assertNotIn(str(self.parent), readonly)
        self.assertEqual(env["HOME"], str(self.root))
        self.assertEqual(env["TMPDIR"], "/tmp")
        self.assertEqual(args[args.index("--tmpfs") + 1], "/tmp")
        self.assertIn("/etc/localtime", readonly)
        self.assertIn("/etc/timezone", readonly)

    async def test_sandbox_temporary_files_are_private_to_each_command(self):
        from xagent.tools.workspace_sandbox import sandbox_available
        if not sandbox_available(self.root):
            self.skipTest("OS sandbox unavailable on this host")
        with tempfile.NamedTemporaryFile(dir="/tmp") as host_file:
            result = await self.tool(
                f'test ! -r "{host_file.name}" && echo "$TMPDIR" && '
                'echo ok > "$TMPDIR/scratch" && cat "$TMPDIR/scratch"'
            )
            self.assertEqual(result["return_code"], 0, result)
        directory, value = result["stdout"].splitlines()
        self.assertEqual(value, "ok")
        if sys.platform == "darwin":
            self.assertEqual(Path(directory).parent, self.root)
            self.assertFalse(Path(directory).exists())
        else:
            self.assertEqual(directory, "/tmp")
        result = await self.tool('test ! -e "$TMPDIR/scratch"')
        self.assertEqual(result["return_code"], 0, result)

    async def test_sandbox_local_time_and_python_workers(self):
        from xagent.tools.workspace_sandbox import sandbox_available
        if not sandbox_available(self.root):
            self.skipTest("OS sandbox unavailable on this host")
        (self.root / "worker.py").write_text(
            "import multiprocessing as mp, time, zoneinfo\n"
            "def worker(queue):\n"
            "    queue.put((time.strftime('%z'), str(zoneinfo.ZoneInfo('Asia/Shanghai'))))\n"
            "if __name__ == '__main__':\n"
            "    ctx = mp.get_context('spawn')\n"
            "    queue = ctx.Queue()\n"
            "    child = ctx.Process(target=worker, args=(queue,))\n"
            "    child.start()\n"
            "    child.join(5)\n"
            "    assert child.exitcode == 0\n"
            "    print(*queue.get(timeout=2))\n"
        )
        result = await self.tool("date +%z && python3 worker.py", timeout=12)
        offset = time.strftime("%z")
        self.assertEqual(result["return_code"], 0, result)
        self.assertEqual(result["stdout"].splitlines(), [offset, f"{offset} Asia/Shanghai"])
