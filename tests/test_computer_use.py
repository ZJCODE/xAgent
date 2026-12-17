"""Opt-in Mac smoke test, with an isolated AppKit fixture and a real Gateway."""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

import jsonschema
import yaml
from openai import AsyncOpenAI

from tests import test_device_gateway as gateway
from tests.test_agent_chat_flow import InMemoryMessageStorage
from xagent.core.config import AgentConfig, ReplyType
from xagent.core.handlers.message import MessageHandler
from xagent.core.handlers.model import ChatToolCall, ModelClient
from xagent.core.providers import ReasoningConfig
from xagent.core.tooling.computer import COMPUTER_SPEC, ComputerFrame
from xagent.core.tooling.executor import ToolExecutor
from xagent.core.tooling.manager import ToolManager
from xagent.tools.device_tool import create_device_tool


class ComputerBatchTests(unittest.TestCase):
    def test_resume_thinking_preserves_history_and_fills_only_missing_field(self):
        model = ModelClient(None, "deepseek-flash", provider_name="deepseek")
        fast = {"role": "assistant", "tool_calls": [{"id": "a"}]}
        prior = dict(fast, reasoning_content="prior")
        messages = model._build_create_params([prior, fast], None, None, False)["messages"]
        self.assertEqual([m["reasoning_content"] for m in messages], ["prior", ""])
        self.assertNotIn("reasoning_content", fast)

    def test_fast_path_only_for_initial_simple_motor_request(self):
        frame = ComputerFrame("mac-test", "observed", initial_screen=True)
        self.assertTrue(frame.fast_action("点击输入框并输入 Mac 42", None))
        self.assertFalse(frame.fast_action("分析数据并点击合适的项目", None))
        self.assertFalse(frame.fast_action("Click if the total is correct", None))
        self.assertFalse(frame.fast_action("Click", ReasoningConfig(enabled=True)))
        self.assertFalse(ComputerFrame("mac-test", "after").fast_action("Click", None))

    def test_action_schema_rejects_mixed_fields_before_dispatch(self):
        spec = ComputerFrame("mac", "latest", supports_batch=True).spec
        validator = jsonschema.Draft202012Validator(spec["function"]["parameters"])
        write = {"action": "type", "text": "test"}
        mixed = dict(write, x=1, y=2)
        self.assertTrue(validator.is_valid(write))
        self.assertFalse(validator.is_valid(mixed))
        self.assertFalse(validator.is_valid({"action": "batch", "actions": [write, mixed]}))
        self.assertFalse(validator.is_valid({"action": "click", "x": 3}))

    def test_device_input_only_binds_missing_frame_on_observed_device(self):
        frame = ComputerFrame("mac", "fresh")

        def routed(device, params):
            args = dict(action="call", device_id=device, capability="computer", params=params)
            call = ChatToolCall("c", "device", json.dumps(args))
            return json.loads(frame.expand(call).arguments)["params"]

        click = dict(action="click", x=1, y=2)
        self.assertEqual(routed("mac", click), dict(click, frame_id="fresh"))
        self.assertEqual(routed("other", click), click)
        self.assertEqual(routed("mac", {}), {})
        self.assertEqual(routed("mac", dict(click, frame_id="old"))["frame_id"], "old")

    def test_batch_is_opt_in_and_routes_to_the_observed_frame(self):
        old = ComputerFrame("demo", "old")
        live = ComputerFrame("mac-test", "latest", supports_batch=True)
        self.assertNotIn("actions", old.spec["function"]["parameters"]["properties"])
        self.assertIn("actions", live.spec["function"]["parameters"]["properties"])
        actions = [{"action": "click", "x": 40, "y": 99}, {"action": "type", "text": "Mac 42"}]
        call = ChatToolCall("c", "computer", json.dumps({
            "action": "batch", "actions": actions, "frame_id": "wrong",
        }))
        routed = live.expand(call)
        self.assertEqual(routed.name, "device")
        self.assertEqual(json.loads(routed.arguments), {
            "action": "call", "device_id": "mac-test", "capability": "computer",
            "params": {"action": "batch", "frame_id": "latest", "actions": actions},
        })


@unittest.skipUnless(os.getenv("XAGENT_COMPUTER_NODE"), "requires a desktop-enabled Mac node")
class ComputerSmoke(unittest.TestCase):
    def test_gateway(self):
        fixture = gateway.DeviceGatewayAndVoiceProxyTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        port = gateway._free_port()
        proxy = gateway._BackgroundHTTPServer(fixture.web_server.device_app, port)
        proxy.start()
        self.addCleanup(proxy.stop)
        service = fixture.service_a
        proc = subprocess.Popen(
            [os.environ["XAGENT_COMPUTER_NODE"], "computer", f"ws://127.0.0.1:{port}/a/alpha", "demo"],
            stdin=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        with proc.stdin as pipe:
            pipe.write(service.create_pairing()["pairing_code"] + "\n")
        for _ in range(100):
            if service.devices or proc.poll() is not None:
                break
            time.sleep(.05)
        self.assertTrue(service.devices)
        fixture.bg_a.call_coro(self.exercise(service, fixture.dir_a), timeout=150)

    async def exercise(self, service, workspace):
        tool = create_device_tool(service)
        executor = ToolExecutor(ToolManager([tool]), InMemoryMessageStorage(), None, workspace_dir=workspace)
        device = next(iter(service.devices))
        common = dict(action="call", device_id=device, capability="computer")

        async def step(call):
            executor.begin_see_image_turn()
            msg, _ = await executor.execute_single(call)
            result = json.loads(msg["content"])
            self.assertEqual(result["status"], "success", result)
            paths = executor.pending_see_image_paths()
            self.assertEqual(len(paths), 1)
            return result["data"], paths

        def command(params):
            return dict(name="device", arguments=json.dumps(dict(**common, params=params)))

        def prompt(text, paths):
            messages = [dict(role="user", name=AgentConfig.CURRENT_TASK_NAME, content=text)]
            MessageHandler.apply_see_image_paths(messages, paths, workspace_dir=workspace)
            self.assertEqual(messages[0]["content"][-1]["type"], "image_url")
            return messages

        frame, paths = await step(command({}))
        frame_id = frame["frame_id"]
        args = dict(action="click", frame_id=frame_id, x=245, y=210)
        call = command(args)
        config = os.getenv("XAGENT_FLASH_CONFIG")
        if config:
            provider = yaml.safe_load(Path(config).read_text())["provider"]
            self.assertEqual(provider["name"], "deepseek")
            client = AsyncOpenAI(api_key=provider["api_key"], base_url="https://api.deepseek.com")
            model = ModelClient(client, "deepseek-flash", provider_name="deepseek", max_tokens=2048)
            binding = executor.computer_frame
            self.assertIsNotNone(binding)
            task = (f"Click Tokyo in the screenshot ({frame['width']}x{frame['height']} pixels). "
                    "Call computer once with action=click and x,y in pixels.")
            started = time.monotonic()
            self.assertTrue(binding.fast_action(task, None))
            fast = ModelClient(client, "deepseek-flash", provider_name="deepseek",
                               reasoning=ReasoningConfig(enabled=False), max_tokens=2048)
            kind, calls = await fast.call(prompt(task, paths), [tool.tool_spec, COMPUTER_SPEC])
            print("Flash decision seconds:", round(time.monotonic() - started, 3))
            self.assertEqual(kind, ReplyType.TOOL_CALL, calls)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].name, "computer")
            call = binding.expand(calls[0])
            self.assertEqual(call.name, "device")
            proposed = json.loads(call.arguments)
            for k, v in common.items():
                self.assertEqual(proposed[k], v)
            self.assertEqual(proposed["params"]["action"], "click")
            print("Flash click", proposed["params"]["x"], proposed["params"]["y"])
        after, new_paths = await step(call)
        self.assertNotEqual(after["frame_id"], frame_id)
        self.assertNotEqual((workspace / paths[0]).read_bytes(), (workspace / new_paths[0]).read_bytes())
        stale = await tool(**common, params=args)
        self.assertEqual(stale["status"], "error")
        self.assertIn("stale", stale["message"])
        if config:
            messages = prompt("Read the Selected label. Reply with only the chosen city.", new_paths)
            messages.extend([
                {"role": "assistant", "content": None, "tool_calls": [call.as_chat_function()]},
                {"role": "tool", "tool_call_id": call.call_id, "content": "Check the updated screenshot."},
            ])
            kind, answer = await model.call(messages, [])
            await client.close()
            self.assertEqual(kind, ReplyType.SIMPLE_REPLY)
            print("Flash readback:", answer)
            self.assertEqual(answer.strip(), "Tokyo")
