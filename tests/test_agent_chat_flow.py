import asyncio
import json
import copy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from xagent.core.agent import Agent
from xagent.core.context.diagnostics import TurnClock
from xagent.core.config import AgentConfig, ReplyType
from xagent.core.handlers.message import MessageHandler
from xagent.core.handlers.model import (
    ChatToolCall,
    ModelClient,
    ModelErrorEvent,
    ModelStreamEvent,
)
from xagent.core.providers import (
    MODEL_API_ANTHROPIC_MESSAGES,
    MODEL_API_OPENAI_RESPONSES,
    PROVIDER_ANTHROPIC,
    PROVIDER_CUSTOM,
    PROVIDER_DEEPSEEK,
    PROVIDER_QWEN,
    ReasoningConfig,
)
from xagent.core.runtime import ScheduledDeliveryContext, scheduled_delivery_context
from xagent.core.tooling.executor import ToolDisplayResult, ToolExecutor
from xagent.core.tooling.manager import ToolManager
from xagent.core.working_context import WorkingContextView
from xagent.integrations.langfuse import NoopObservabilityRuntime
from xagent.schemas import Message, MessageType, RoleType
from xagent.tools.artifact_tool import create_send_file_tool
from xagent.tools.see_image_tool import create_view_image_tool


class InMemoryMessageStorage:
    def __init__(self, initial_messages=None):
        self.messages = list(initial_messages or [])
        self.last_count = None
        self.last_offset = None

    async def add_messages(self, messages, **kwargs):
        items = messages if isinstance(messages, list) else [messages]
        self.messages.extend(items)
        return list(items)

    async def get_messages(self, count: int = 20, offset: int = 0):
        self.last_count = count
        self.last_offset = offset
        if count <= 0:
            return []
        end = len(self.messages) - offset if offset else len(self.messages)
        start = max(0, end - count)
        return self.messages[start:end]

    async def clear_messages(self) -> None:
        self.messages.clear()


class FakeToolManager:
    def __init__(self, tools=None):
        self._tools = dict(tools or {})
        self.cached_tool_specs = None

    def select_tool_names(self, *, channel=None):
        return list(self._tools)

    def select_tool_specs(self, *, channel=None):
        return self.cached_tool_specs

    def get_tool(self, name):
        return self._tools.get(name)


class FakeMemoryHandler:
    def __init__(self):
        self.experience_messages = None
        self.maintenance_calls = 0
        self.maintenance_force = None

    async def get_recent_context(self):
        return ""

    def schedule_experience_write(self, messages):
        self.experience_messages = messages

    async def run_maintenance(self, force=False, trigger="count"):
        self.maintenance_calls += 1
        self.maintenance_force = force
        return False


class FakeTurnObservation:
    def __init__(self):
        self.input = None
        self.output = None
        self.error = None

    def set_input(self, messages):
        self.input = messages

    def set_output(self, content):
        self.output = content

    def set_error(self, *, error_id, code, message):
        self.error = {"error_id": error_id, "code": code, "message": message}


class _FakeAgentTurnCtx:
    def __init__(self, parent):
        self._parent = parent

    def __enter__(self):
        self._parent.entered = True
        return self._parent.turn_obs

    def __exit__(self, exc_type, exc, traceback):
        self._parent.exited = True
        return False


class FakeObservabilityRuntime:
    enabled = True

    def __init__(self):
        self.turn_kwargs = None
        self.tool_calls = []
        self.entered = False
        self.exited = False
        self.flushed = False
        self.turn_obs = FakeTurnObservation()

    def create_client(self, client_kwargs):
        return None

    def agent_turn(self, **kwargs):
        self.turn_kwargs = kwargs
        self.turn_obs = FakeTurnObservation()
        return _FakeAgentTurnCtx(self)

    def tool_call(self, **kwargs):
        self.tool_calls.append(kwargs)

        class _ToolObs:
            def set_output(self, content):
                return None

            def set_error(self, message):
                return None

        class _Ctx:
            def __enter__(self_inner):
                return _ToolObs()

            def __exit__(self_inner, exc_type, exc, tb):
                return False

        return _Ctx()

    async def flush(self):
        self.flushed = True


class CapturingModelClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.instructions_calls = []

    async def model_turn_events(self, messages, tool_specs, instructions=None, stream=False):
        self.calls.append(messages)
        self.instructions_calls.append(instructions)
        reply_type, response = self.responses.pop(0)
        if reply_type == ReplyType.SIMPLE_REPLY:
            text = str(response)
            if stream:
                yield ModelStreamEvent(type="delta", delta=text)
            else:
                yield ModelStreamEvent(type="delta", delta=text)
            return
        if reply_type == ReplyType.TOOL_CALL:
            tool_calls = response
            if isinstance(tool_calls, list) and tool_calls and hasattr(tool_calls[0], "name"):
                chat_tool_calls = [
                    ChatToolCall(
                        call_id=getattr(tool_call, "call_id", "call-1"),
                        name=tool_call.name,
                        arguments=getattr(tool_call, "arguments", "{}"),
                    )
                    for tool_call in tool_calls
                ]
            else:
                chat_tool_calls = tool_calls
            yield ModelStreamEvent(type="tool_calls", tool_calls=chat_tool_calls)
            return
        if reply_type == ReplyType.ERROR:
            yield ModelStreamEvent(type="error", error=response)
            return
        raise AssertionError(f"Unexpected reply type: {reply_type}")

    async def call(self, messages, tool_specs, instructions=None, stream=False, store_reply=None):
        self.calls.append(messages)
        self.instructions_calls.append(instructions)
        return self.responses.pop(0)


class SnapshotModelClient(CapturingModelClient):
    async def model_turn_events(self, messages, tool_specs, instructions=None, stream=False):
        async for event in super().model_turn_events(
            copy.deepcopy(messages),
            tool_specs,
            instructions,
            stream,
        ):
            yield event


class CapturingStreamingModelClient(CapturingModelClient):
    def __init__(self, stream_turns):
        super().__init__(responses=[])
        self.stream_turns = list(stream_turns)
        self.stream_calls = []

    async def model_turn_events(self, messages, tool_specs, instructions=None, stream=False):
        self.calls.append(messages)
        self.instructions_calls.append(instructions)
        self.stream_calls.append(stream)
        for event in self.stream_turns.pop(0):
            yield event


class PausingStreamingModelClient(CapturingModelClient):
    def __init__(self, release_event):
        super().__init__(responses=[])
        self.paused = asyncio.Event()
        self.release_event = release_event
        self.stream_calls = []

    async def model_turn_events(self, messages, tool_specs, instructions=None, stream=False):
        self.calls.append(messages)
        self.instructions_calls.append(instructions)
        self.stream_calls.append(stream)
        yield ModelStreamEvent(type="delta", delta="Hel")
        self.paused.set()
        await self.release_event.wait()
        yield ModelStreamEvent(type="delta", delta="lo")


class FakeToolExecutor:
    def __init__(self):
        self.seen_input_messages = []

    async def handle_tool_calls(self, tool_calls, input_messages, max_concurrent_tools, **kwargs):
        self.seen_input_messages.append(list(input_messages))
        input_messages.extend([
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "lookup result"},
        ])
        return None


class FakeAttachmentToolExecutor:
    def __init__(self, display_result):
        self.display_result = display_result

    async def handle_tool_calls(self, tool_calls, input_messages, max_concurrent_tools, **kwargs):
        input_messages.extend([
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "send_file", "arguments": "{}"},
                }],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": self.display_result.description},
        ])
        return self.display_result


class FakeToolCall:
    def __init__(self, name="lookup", arguments="{}", call_id="call-1"):
        self.type = "function"
        self.name = name
        self.arguments = arguments
        self.call_id = call_id


class FakeChatCompletions:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeResponses:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeOpenAIClient:
    def __init__(self, responses=None, response_api_responses=None):
        responses = responses or []
        self.chat_completions = FakeChatCompletions(responses)
        self.chat = SimpleNamespace(completions=self.chat_completions)
        self.responses_api = FakeResponses(response_api_responses or [])
        self.responses = self.responses_api


class FakeAnthropicMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


class FakeAnthropicClient:
    def __init__(self, responses):
        self.messages = FakeAnthropicMessages(responses)


class AsyncChunkStream:
    def __init__(self, chunks):
        self._chunks = iter(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration


def _chat_response(content=None, tool_calls=None, reasoning_content=None):
    message = SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        reasoning_content=reasoning_content,
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")])


def _anthropic_response(content):
    tools = any(block["type"] == "tool_use" for block in content)
    return SimpleNamespace(content=content, stop_reason="tool_use" if tools else "end_turn")


def _responses_response(output_text=None, output=None):
    return SimpleNamespace(status="completed", output_text=output_text, output=output or [])


class ModelClientResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_stream_response_preserves_text_on_tool_calls(self):
        raw_tool_call = SimpleNamespace(
            id="call-1",
            type="function",
            function=SimpleNamespace(name="lookup", arguments="{}"),
        )
        response = _chat_response(content="I will look that up first.", tool_calls=[raw_tool_call])

        model = ModelClient(client=FakeOpenAIClient([response]), model="test-model")
        reply_type, payload = await model.call(messages=[], tool_specs=[{"type": "function", "function": {"name": "lookup"}}])

        self.assertEqual(reply_type, ReplyType.TOOL_CALL)
        self.assertEqual(payload[0].call_id, "call-1")
        self.assertEqual(payload[0].name, "lookup")
        self.assertEqual(payload[0].arguments, "{}")
        self.assertEqual(payload[0].assistant_content, "I will look that up first.")

    async def test_non_stream_tool_calls_preserve_reasoning_content(self):
        raw_tool_call = SimpleNamespace(
            id="call-1",
            type="function",
            function=SimpleNamespace(name="lookup", arguments="{}"),
        )
        response = _chat_response(
            tool_calls=[raw_tool_call],
            reasoning_content="I need to inspect local state before answering.",
        )

        model = ModelClient(client=FakeOpenAIClient([response]), model="test-model")
        reply_type, payload = await model.call(messages=[], tool_specs=[{"type": "function", "function": {"name": "lookup"}}])

        self.assertEqual(reply_type, ReplyType.TOOL_CALL)
        self.assertEqual(payload[0].reasoning_content, "I need to inspect local state before answering.")

    async def test_model_turn_events_non_stream_preserves_text_and_tool_calls(self):
        raw_tool_call = SimpleNamespace(
            id="call-1",
            type="function",
            function=SimpleNamespace(name="lookup", arguments="{}"),
        )
        client = FakeOpenAIClient([
            _chat_response(content="I will look that up first.", tool_calls=[raw_tool_call])
        ])
        model = ModelClient(client=client, model="test-model")

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
                stream=False,
            )
        ]

        self.assertEqual([event.type for event in events], ["text", "tool_calls"])
        self.assertEqual(events[0].delta, "I will look that up first.")
        self.assertEqual(events[1].tool_calls[0].assistant_content, "I will look that up first.")
        self.assertFalse(client.chat_completions.calls[0]["stream"])

    async def test_call_uses_chat_completions_with_system_message(self):
        client = FakeOpenAIClient([_chat_response(content="ok")])
        model = ModelClient(client=client, model="test-model")

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
            instructions="Core Rules",
        )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "ok")
        call = client.chat_completions.calls[0]
        self.assertEqual(call["model"], "test-model")
        self.assertEqual(call["messages"][0], {"role": "system", "content": "Core Rules"})
        self.assertEqual(call["messages"][1], {"role": "user", "content": "hello"})
        self.assertEqual(call["tool_choice"], "auto")
        self.assertNotIn("reasoning_effort", call)
        self.assertEqual(call["max_completion_tokens"], AgentConfig.DEFAULT_MAX_TOKENS)

    async def test_call_retries_retryable_provider_errors(self):
        class StatusError(Exception):
            def __init__(self, status_code, message="fail"):
                super().__init__(message)
                self.status_code = status_code

        client = FakeOpenAIClient([
            ConnectionError("temporary network blip"),
            _chat_response(content="recovered"),
        ])
        model = ModelClient(client=client, model="test-model")

        with patch.object(AgentConfig, "RETRY_ATTEMPTS", 3), patch.object(AgentConfig, "RETRY_MIN_WAIT", 0), patch.object(AgentConfig, "RETRY_MAX_WAIT", 0):
            reply_type, payload = await model.call(
                messages=[{"role": "user", "content": "hello"}],
                tool_specs=None,
            )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "recovered")
        self.assertEqual(len(client.chat_completions.calls), 2)

        auth_client = FakeOpenAIClient([StatusError(401, "invalid api key")])
        auth_model = ModelClient(client=auth_client, model="test-model")
        with patch.object(AgentConfig, "RETRY_ATTEMPTS", 3), patch.object(AgentConfig, "RETRY_MIN_WAIT", 0), patch.object(AgentConfig, "RETRY_MAX_WAIT", 0):
            reply_type, payload = await auth_model.call(
                messages=[{"role": "user", "content": "hello"}],
                tool_specs=None,
            )

        self.assertEqual(reply_type, ReplyType.ERROR)
        self.assertEqual(payload.code, "model_auth_failed")
        self.assertEqual(len(auth_client.chat_completions.calls), 1)

    async def test_chat_reasoning_and_output_limits_map_by_provider(self):
        deepseek_client = FakeOpenAIClient([_chat_response(content="ok")])
        deepseek = ModelClient(
            client=deepseek_client,
            model="deepseek-v4-pro",
            provider_name=PROVIDER_DEEPSEEK,
            max_tokens=6000,
            reasoning=ReasoningConfig(enabled=True, effort="max"),
        )
        await deepseek.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        deepseek_call = deepseek_client.chat_completions.calls[0]
        self.assertEqual(deepseek_call["max_tokens"], 6000)
        self.assertEqual(deepseek_call["reasoning_effort"], "max")
        self.assertEqual(deepseek_call["extra_body"], {"thinking": {"type": "enabled"}})
        self.assertNotIn("max_completion_tokens", deepseek_call)

        deepseek_low_client = FakeOpenAIClient([_chat_response(content="ok")])
        deepseek_low = ModelClient(
            client=deepseek_low_client,
            model="deepseek-v4-flash",
            provider_name=PROVIDER_DEEPSEEK,
            reasoning=ReasoningConfig(enabled=True, effort="low"),
        )
        await deepseek_low.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        deepseek_low_call = deepseek_low_client.chat_completions.calls[0]
        self.assertEqual(deepseek_low_call["reasoning_effort"], "low")
        self.assertEqual(deepseek_low_call["extra_body"], {"thinking": {"type": "enabled"}})

        deepseek_maintenance_client = FakeOpenAIClient([_chat_response(content="ok")])
        deepseek_maintenance = ModelClient(
            client=deepseek_maintenance_client,
            model="deepseek-v4-flash",
            provider_name=PROVIDER_DEEPSEEK,
            max_tokens=AgentConfig.WORKING_CONTEXT_SUMMARY_MAX_TOKENS,
            reasoning=ReasoningConfig(enabled=False),
        )
        await deepseek_maintenance.call(
            messages=[{"role": "user", "content": "summarize"}],
            tool_specs=None,
        )
        maintenance_call = deepseek_maintenance_client.chat_completions.calls[0]
        self.assertEqual(
            maintenance_call["max_tokens"],
            AgentConfig.WORKING_CONTEXT_SUMMARY_MAX_TOKENS,
        )
        self.assertEqual(
            maintenance_call["extra_body"],
            {"thinking": {"type": "disabled"}},
        )
        self.assertNotIn("reasoning_effort", maintenance_call)

        qwen_client = FakeOpenAIClient([_chat_response(content="ok")])
        qwen = ModelClient(
            client=qwen_client,
            model="qwen3.7-max",
            provider_name=PROVIDER_QWEN,
            max_tokens=7000,
            reasoning=ReasoningConfig(enabled=True, budget_tokens=4096),
        )
        await qwen.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        qwen_call = qwen_client.chat_completions.calls[0]
        self.assertEqual(qwen_call["max_tokens"], 7000)
        self.assertEqual(
            qwen_call["extra_body"],
            {"enable_thinking": True, "thinking_budget": 4096},
        )
        self.assertNotIn("reasoning_effort", qwen_call)

        custom_client = FakeOpenAIClient([_chat_response(content="ok")])
        custom = ModelClient(
            client=custom_client,
            model="custom-model",
            provider_name=PROVIDER_CUSTOM,
            max_tokens=5000,
            reasoning=ReasoningConfig(enabled=False),
        )
        await custom.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        custom_call = custom_client.chat_completions.calls[0]
        self.assertEqual(custom_call["max_completion_tokens"], 5000)
        self.assertEqual(custom_call["reasoning_effort"], "none")

    async def test_call_uses_responses_api_when_selected(self):
        client = FakeOpenAIClient(response_api_responses=[_responses_response(output_text="ok")])
        model = ModelClient(
            client=client,
            model="test-model",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=[{
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Look up data",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
            instructions=[{"role": "system", "name": "core", "content": "Core Rules"}],
        )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "ok")
        call = client.responses_api.calls[0]
        self.assertEqual(call["model"], "test-model")
        self.assertEqual(call["instructions"], "Core Rules")
        self.assertEqual(call["input"], [{"role": "user", "content": "hello"}])
        self.assertFalse(call["store"])
        self.assertEqual(call["tool_choice"], "auto")
        self.assertEqual(call["include"], ["reasoning.encrypted_content"])
        self.assertEqual(
            call["tools"],
            [{
                "type": "function",
                "name": "lookup",
                "description": "Look up data",
                "parameters": {"type": "object", "properties": {}},
                "strict": False,
            }],
        )

    async def test_responses_reasoning_and_output_limit_mapping(self):
        client = FakeOpenAIClient(response_api_responses=[_responses_response(output_text="ok")])
        model = ModelClient(
            client=client,
            model="gpt-5.6-sol",
            model_api=MODEL_API_OPENAI_RESPONSES,
            max_tokens=12000,
            reasoning=ReasoningConfig(enabled=True, effort="high"),
        )

        await model.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)

        call = client.responses_api.calls[0]
        self.assertEqual(call["max_output_tokens"], 12000)
        self.assertEqual(call["reasoning"], {"effort": "high"})

        max_client = FakeOpenAIClient(response_api_responses=[_responses_response(output_text="ok")])
        max_model = ModelClient(
            client=max_client,
            model="gpt-5.6-sol",
            model_api=MODEL_API_OPENAI_RESPONSES,
            reasoning=ReasoningConfig(enabled=True, effort="max"),
        )
        await max_model.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        self.assertEqual(max_client.responses_api.calls[0]["reasoning"], {"effort": "max"})

    async def test_responses_tool_call_preserves_replay_items(self):
        response_items = [
            {"type": "reasoning", "encrypted_content": "encrypted"},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "lookup",
                "arguments": '{"query": "x"}',
            },
        ]
        client = FakeOpenAIClient(response_api_responses=[
            _responses_response(output=response_items)
        ])
        model = ModelClient(
            client=client,
            model="test-model",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "lookup"}],
            tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
        )

        self.assertEqual(reply_type, ReplyType.TOOL_CALL)
        self.assertEqual(payload[0].call_id, "call-1")
        self.assertEqual(payload[0].name, "lookup")
        self.assertEqual(payload[0].arguments, '{"query": "x"}')
        self.assertEqual(payload[0].response_items, response_items)

    async def test_call_uses_anthropic_messages_backend(self):
        client = FakeAnthropicClient([
            _anthropic_response([{"type": "text", "text": "ok"}])
        ])
        model = ModelClient(
            client=client,
            model="claude-test",
            model_api=MODEL_API_ANTHROPIC_MESSAGES,
            max_tokens=1234,
        )

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=[{
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Look up data",
                    "parameters": {"type": "object", "properties": {}},
                },
            }],
            instructions="Core Rules",
        )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "ok")
        call = client.messages.calls[0]
        self.assertEqual(call["model"], "claude-test")
        self.assertEqual(call["max_tokens"], 1234)
        self.assertEqual(call["system"], "Core Rules")
        self.assertEqual(call["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(
            call["tools"],
            [{
                "name": "lookup",
                "description": "Look up data",
                "input_schema": {"type": "object", "properties": {}},
            }],
        )
        self.assertEqual(call["tool_choice"], {"type": "auto"})

    async def test_anthropic_reasoning_modes_map_to_messages_api(self):
        adaptive_client = FakeAnthropicClient([_anthropic_response([{"type": "text", "text": "ok"}])])
        adaptive = ModelClient(
            client=adaptive_client,
            model="claude-opus-4-6",
            provider_name=PROVIDER_ANTHROPIC,
            model_api=MODEL_API_ANTHROPIC_MESSAGES,
            max_tokens=16000,
            reasoning=ReasoningConfig(enabled=True, effort="high"),
        )
        await adaptive.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        adaptive_call = adaptive_client.messages.calls[0]
        self.assertEqual(adaptive_call["thinking"], {"type": "adaptive", "display": "omitted"})
        self.assertEqual(adaptive_call["output_config"], {"effort": "high"})

        budget_client = FakeAnthropicClient([_anthropic_response([{"type": "text", "text": "ok"}])])
        budget = ModelClient(
            client=budget_client,
            model="claude-sonnet-4-20250514",
            provider_name=PROVIDER_ANTHROPIC,
            model_api=MODEL_API_ANTHROPIC_MESSAGES,
            reasoning=ReasoningConfig(enabled=True, budget_tokens=4096),
        )
        await budget.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        budget_call = budget_client.messages.calls[0]
        self.assertEqual(budget_call["max_tokens"], AgentConfig.DEFAULT_MAX_TOKENS)
        self.assertEqual(budget_call["thinking"], {"type": "enabled", "budget_tokens": 4096})
        self.assertNotIn("output_config", budget_call)

        disabled_client = FakeAnthropicClient([_anthropic_response([{"type": "text", "text": "ok"}])])
        disabled = ModelClient(
            client=disabled_client,
            model="claude-opus-4-6",
            provider_name=PROVIDER_ANTHROPIC,
            model_api=MODEL_API_ANTHROPIC_MESSAGES,
            reasoning=ReasoningConfig(enabled=False),
        )
        await disabled.call(messages=[{"role": "user", "content": "hello"}], tool_specs=None)
        self.assertEqual(disabled_client.messages.calls[0]["thinking"], {"type": "disabled"})

    def test_anthropic_normalization_preserves_omitted_and_redacted_thinking(self):
        blocks = ModelClient._normalize_anthropic_content_blocks([
            SimpleNamespace(type="thinking", thinking="", signature="sig-omitted"),
            SimpleNamespace(type="redacted_thinking", data="encrypted-redaction"),
            SimpleNamespace(type="tool_use", id="toolu_1", name="lookup", input={}),
        ])

        self.assertEqual(
            blocks,
            [
                {"type": "thinking", "thinking": "", "signature": "sig-omitted"},
                {"type": "redacted_thinking", "data": "encrypted-redaction"},
                {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {}},
            ],
        )

    def test_anthropic_stream_preserves_empty_signature_and_redacted_block(self):
        content_blocks = {}
        ModelClient._merge_anthropic_stream_event(
            content_blocks,
            SimpleNamespace(
                type="content_block_start",
                index=0,
                content_block=SimpleNamespace(type="thinking", thinking=""),
            ),
        )
        ModelClient._merge_anthropic_stream_event(
            content_blocks,
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="signature_delta", signature="sig-stream"),
            ),
        )
        ModelClient._merge_anthropic_stream_event(
            content_blocks,
            SimpleNamespace(
                type="content_block_start",
                index=1,
                content_block=SimpleNamespace(type="redacted_thinking", data="encrypted"),
            ),
        )

        self.assertEqual(content_blocks[0], {"type": "thinking", "thinking": "", "signature": "sig-stream"})
        self.assertEqual(content_blocks[1], {"type": "redacted_thinking", "data": "encrypted"})

    async def test_anthropic_stream_hides_thinking_but_replays_it_with_tools(self):
        stream = AsyncChunkStream([
            SimpleNamespace(
                type="content_block_start",
                index=0,
                content_block=SimpleNamespace(type="thinking", thinking=""),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="thinking_delta", thinking="private thought"),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="signature_delta", signature="sig"),
            ),
            SimpleNamespace(type="content_block_stop", index=0),
            SimpleNamespace(
                type="content_block_start",
                index=1,
                content_block=SimpleNamespace(type="tool_use", id="toolu_1", name="lookup"),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=1,
                delta=SimpleNamespace(type="input_json_delta", partial_json='{"query":"x"}'),
            ),
            SimpleNamespace(type="content_block_stop", index=1),
            SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="tool_use")),
            SimpleNamespace(type="message_stop"),
        ])
        client = FakeAnthropicClient([stream])
        model = ModelClient(
            client=client,
            model="claude-opus-4-6",
            provider_name=PROVIDER_ANTHROPIC,
            model_api=MODEL_API_ANTHROPIC_MESSAGES,
        )

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup"}}],
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in events], ["tool_calls"])
        self.assertEqual(
            events[0].tool_calls[0].content_blocks[0],
            {"type": "thinking", "thinking": "private thought", "signature": "sig"},
        )

    async def test_anthropic_tool_call_preserves_content_blocks_for_next_turn(self):
        response_blocks = [
            {"type": "thinking", "thinking": "Need a lookup.", "signature": "sig"},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"query": "x"}},
        ]
        client = FakeAnthropicClient([_anthropic_response(response_blocks)])
        model = ModelClient(client=client, model="claude-test", model_api=MODEL_API_ANTHROPIC_MESSAGES)

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=[{
                "type": "function",
                "function": {"name": "lookup", "parameters": {"type": "object"}},
            }],
        )

        self.assertEqual(reply_type, ReplyType.TOOL_CALL)
        self.assertEqual(payload[0].call_id, "toolu_1")
        self.assertEqual(payload[0].name, "lookup")
        self.assertEqual(payload[0].arguments, '{"query": "x"}')
        self.assertEqual(payload[0].content_blocks, response_blocks)

    async def test_anthropic_request_replays_assistant_tool_content_blocks(self):
        content_blocks = [
            {"type": "thinking", "thinking": "Need a lookup.", "signature": "sig"},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"query": "x"}},
        ]
        client = FakeAnthropicClient([
            _anthropic_response([{"type": "text", "text": "done"}])
        ])
        model = ModelClient(client=client, model="claude-test", model_api=MODEL_API_ANTHROPIC_MESSAGES)

        await model.call(
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "toolu_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"query": "x"}'},
                    }],
                    "content_blocks": content_blocks,
                },
                {"role": "tool", "tool_call_id": "toolu_1", "content": "lookup result"},
            ],
            tool_specs=None,
        )

        call = client.messages.calls[0]
        self.assertEqual(call["messages"][0], {"role": "assistant", "content": content_blocks})
        self.assertEqual(
            call["messages"][1],
            {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": "lookup result",
                }],
            },
        )

    async def test_call_strips_top_level_message_names(self):
        client = FakeOpenAIClient([_chat_response(content="ok")])
        model = ModelClient(client=client, model="test-model")
        instruction_messages = [
            {
                "role": "system",
                "name": AgentConfig.CORE_INTERACTION_RULES_NAME,
                "content": "Core Rules",
            },
            {
                "role": "system",
                "name": AgentConfig.TOOL_POLICY_NAME,
                "content": "<tool_policy>Policy</tool_policy>",
            },
        ]
        user_messages = [
            {
                "role": "user",
                "name": AgentConfig.CURRENT_TASK_NAME,
                "content": "<current_task>Task</current_task>",
            }
        ]

        reply_type, payload = await model.call(
            messages=user_messages,
            tool_specs=None,
            instructions=instruction_messages,
        )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "ok")
        call = client.chat_completions.calls[0]
        self.assertEqual(
            call["messages"],
            [
                {"role": "system", "content": "Core Rules\n\n<tool_policy>Policy</tool_policy>"},
                {"role": "user", "content": "<current_task>Task</current_task>"},
            ],
        )
        self.assertEqual(instruction_messages[0]["name"], AgentConfig.CORE_INTERACTION_RULES_NAME)
        self.assertEqual(user_messages[0]["name"], AgentConfig.CURRENT_TASK_NAME)

    async def test_call_coalesces_system_layers_for_multimodal_chat_messages(self):
        client = FakeOpenAIClient([_chat_response(content="ok")])
        model = ModelClient(client=client, model="test-model")

        reply_type, payload = await model.call(
            messages=[{
                "role": "user",
                "name": AgentConfig.CURRENT_TASK_NAME,
                "content": [
                    {"type": "text", "text": "Inspect this image"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/chart.png"}},
                ],
            }],
            tool_specs=None,
            instructions=[
                {
                    "role": "system",
                    "name": AgentConfig.CORE_INTERACTION_RULES_NAME,
                    "content": "Core Rules",
                },
                {
                    "role": "system",
                    "name": AgentConfig.TOOL_POLICY_NAME,
                    "content": "<tool_policy>Policy</tool_policy>",
                },
            ],
        )

        self.assertEqual(reply_type, ReplyType.SIMPLE_REPLY)
        self.assertEqual(payload, "ok")
        call = client.chat_completions.calls[0]
        self.assertEqual(
            call["messages"],
            [
                {"role": "system", "content": "Core Rules\n\n<tool_policy>Policy</tool_policy>"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect this image"},
                        {"type": "image_url", "image_url": {"url": "https://example.com/chart.png"}},
                    ],
                },
            ],
        )
        self.assertTrue(all("name" not in message for message in call["messages"]))

    def test_strip_message_names_preserves_tool_call_function_names(self):
        messages = [{
            "role": "assistant",
            "name": "assistant_layer",
            "content": None,
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }],
        }]

        stripped = ModelClient._strip_message_names(messages)

        self.assertNotIn("name", stripped[0])
        self.assertEqual(stripped[0]["tool_calls"][0]["function"]["name"], "lookup")

    async def test_stream_text_yields_chunks_and_stores_final_text(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Hel", tool_calls=None))]),
            SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content="lo", tool_calls=None))]),
        ]
        client = FakeOpenAIClient([AsyncChunkStream(chunks)])
        model = ModelClient(client=client, model="test-model")

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "hello"}],
                tool_specs=None,
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in events], ["delta", "delta"])
        self.assertEqual([event.delta for event in events], ["Hel", "lo"])
        self.assertEqual(
            client.chat_completions.calls[0]["stream_options"],
            {"include_usage": True},
        )

    async def test_chat_stream_requests_include_usage(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content="ok", tool_calls=None))]),
            SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1)),
        ]
        client = FakeOpenAIClient([AsyncChunkStream(chunks)])
        model = ModelClient(client=client, model="test-model")

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "hello"}],
                tool_specs=None,
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in events], ["delta"])
        self.assertEqual(events[0].delta, "ok")
        call = client.chat_completions.calls[0]
        self.assertTrue(call["stream"])
        self.assertEqual(call["stream_options"], {"include_usage": True})

    async def test_chat_non_stream_omits_stream_options(self):
        client = FakeOpenAIClient([_chat_response(content="ok")])
        model = ModelClient(client=client, model="test-model")

        await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=None,
        )

        self.assertNotIn("stream_options", client.chat_completions.calls[0])

    async def test_responses_stream_text_yields_chunks_and_stores_final_text(self):
        events = [
            SimpleNamespace(type="response.output_text.delta", delta="Hel"),
            SimpleNamespace(type="response.output_text.delta", delta="lo"),
            SimpleNamespace(type="response.completed", response=_responses_response(output_text="Hello")),
        ]
        client = FakeOpenAIClient(response_api_responses=[AsyncChunkStream(events)])
        model = ModelClient(
            client=client,
            model="test-model",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        turn_events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "hello"}],
                tool_specs=None,
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in turn_events], ["delta", "delta"])
        self.assertEqual([event.delta for event in turn_events], ["Hel", "lo"])

    async def test_stream_tool_calls_accumulates_split_arguments(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                reasoning_content="I should call ",
                tool_calls=None,
                content=None,
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[
                SimpleNamespace(index=0, id="call-1", type="function", function=SimpleNamespace(name="lookup", arguments='{"value"'))
            ], content=None, reasoning_content="the lookup tool."))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[
                SimpleNamespace(index=0, id=None, type=None, function=SimpleNamespace(name=None, arguments=': "ok"}'))
            ], content=None, reasoning_content=None))]),
            SimpleNamespace(choices=[SimpleNamespace(delta={}, finish_reason="tool_calls")]),
        ]
        client = FakeOpenAIClient([AsyncChunkStream(chunks)])
        model = ModelClient(client=client, model="test-model")

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in events], ["tool_calls"])
        self.assertEqual(
            events[0].tool_calls,
            [ChatToolCall(
                call_id="call-1",
                name="lookup",
                arguments='{"value": "ok"}',
                reasoning_content="I should call the lookup tool.",
            )],
        )

    async def test_stream_text_before_tool_call_is_preserved(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                content="I will check.",
                tool_calls=None,
                reasoning_content=None,
            ))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[
                SimpleNamespace(index=0, id="call-1", type="function", function=SimpleNamespace(name="lookup", arguments="{}"))
            ], content=None, reasoning_content=None))]),
            SimpleNamespace(choices=[SimpleNamespace(delta={}, finish_reason="tool_calls")]),
        ]
        client = FakeOpenAIClient([AsyncChunkStream(chunks)])
        model = ModelClient(client=client, model="test-model")

        events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in events], ["delta", "tool_calls"])
        self.assertEqual(events[1].tool_calls[0].call_id, "call-1")
        self.assertEqual(events[1].tool_calls[0].assistant_content, "I will check.")

    async def test_responses_stream_uses_final_tool_item_after_argument_deltas(self):
        events = [
            SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item=SimpleNamespace(
                    type="function_call",
                    id="fc_1",
                    call_id="call-1",
                    name="lookup",
                    arguments="",
                ),
            ),
            SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_1",
                delta='{"value"',
            ),
            SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_1",
                delta=': "ok"}',
            ),
            SimpleNamespace(type="response.output_item.done", output_index=0, item={
                "type": "function_call", "id": "fc_1", "call_id": "call-1",
                "name": "lookup", "arguments": '{"value": "ok"}',
            }),
            SimpleNamespace(type="response.completed", response={"status": "completed"}),
        ]
        client = FakeOpenAIClient(response_api_responses=[AsyncChunkStream(events)])
        model = ModelClient(
            client=client,
            model="test-model",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        turn_events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in turn_events], ["tool_calls"])
        self.assertEqual(turn_events[0].tool_calls[0].call_id, "call-1")
        self.assertEqual(turn_events[0].tool_calls[0].name, "lookup")
        self.assertEqual(turn_events[0].tool_calls[0].arguments, '{"value": "ok"}')
        self.assertEqual(turn_events[0].tool_calls[0].response_items[-1]["type"], "function_call")

    async def test_responses_stream_text_before_tool_call_is_preserved_in_replay(self):
        events = [
            SimpleNamespace(type="response.output_text.delta", delta="I will check."),
            SimpleNamespace(
                type="response.output_item.added",
                output_index=1,
                item=SimpleNamespace(
                    type="function_call",
                    id="fc_1",
                    call_id="call-1",
                    name="lookup",
                    arguments="",
                ),
            ),
            SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=1,
                item=SimpleNamespace(
                    type="function_call",
                    id="fc_1",
                    call_id="call-1",
                    name="lookup",
                    arguments="{}",
                ),
            ),
            SimpleNamespace(type="response.completed", response=_responses_response(output=[
                {"type": "message", "content": [{"type": "output_text", "text": "I will check."}]},
                {"type": "function_call", "id": "fc_1", "call_id": "call-1", "name": "lookup", "arguments": "{}"},
            ])),
        ]
        client = FakeOpenAIClient(response_api_responses=[AsyncChunkStream(events)])
        model = ModelClient(
            client=client,
            model="test-model",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        turn_events = [
            event async for event in model.model_turn_events(
                messages=[{"role": "user", "content": "lookup"}],
                tool_specs=[{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
                stream=True,
            )
        ]

        self.assertEqual([event.type for event in turn_events], ["delta", "tool_calls"])
        self.assertEqual(turn_events[1].tool_calls[0].assistant_content, "I will check.")
        self.assertEqual(turn_events[1].tool_calls[0].response_items[0]["type"], "message")
        self.assertEqual(turn_events[1].tool_calls[0].response_items[0]["content"][0]["text"], "I will check.")

    async def test_model_call_exception_returns_error_event(self):
        class FailingChatCompletions:
            async def create(self, **kwargs):
                raise RuntimeError("provider rejected messages")

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=FailingChatCompletions())
        )
        model = ModelClient(client=client, model="test-model")

        reply_type, payload = await model.call(
            messages=[{"role": "user", "content": "hello"}],
            tool_specs=None,
        )

        self.assertEqual(reply_type, ReplyType.ERROR)
        self.assertIsInstance(payload, ModelErrorEvent)
        self.assertEqual(payload.code, "model_call_failed")
        self.assertEqual(payload.message, "Model call failed.")
        self.assertIn("provider rejected messages", payload.details)


class AgentChatFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_forwards_channel_to_chat(self):
        agent = SimpleNamespace(chat=AsyncMock(return_value="ok"))

        result = await Agent.__call__(
            agent,
            user_message="hello",
            user_id="api-user",
            channel="api",
        )

        self.assertEqual(result, "ok")
        agent.chat.assert_awaited_once_with(
            user_message="hello",
            user_id="api-user",
            image_source=None,
            attachments=None,
            stream=False,
            channel_instructions="",
            channel="api",
        )

    def _build_agent(
        self,
        storage,
        model_client,
        tool_executor=None,
        tools=None,
        memory_handler=None,
        observability=None,
    ):
        agent = Agent.__new__(Agent)
        agent.model = AgentConfig.DEFAULT_MODEL
        agent.system_prompt = ""
        agent._assistant_sender_id = "agent"
        agent.supports_vision = True
        agent.recent_messages = AgentConfig.DEFAULT_RECENT_MESSAGES
        agent.max_agent_loops = AgentConfig.DEFAULT_MAX_AGENT_LOOPS
        agent.max_concurrent_tools = AgentConfig.DEFAULT_MAX_CONCURRENT_TOOLS
        agent.observability = observability or NoopObservabilityRuntime()
        agent.tool_manager = FakeToolManager(tools=tools)
        agent.model_client = model_client
        agent.message_storage = storage
        agent.message_handler = MessageHandler(message_storage=storage, system_prompt="")
        agent.memory_handler = memory_handler or FakeMemoryHandler()
        agent.tool_executor = tool_executor or FakeToolExecutor()
        return agent

    def _write_png(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )

    def _vision_agent(self, workspace, storage, model_client, tools):
        manager = ToolManager(tools=list(tools))
        executor = ToolExecutor(
            tool_manager=manager,
            message_storage=storage,
            client=None,
            workspace_dir=workspace,
        )
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            tool_executor=executor,
            tools=manager._tools,
        )
        agent.workspace_dir = workspace
        agent.message_handler = MessageHandler(
            message_storage=storage,
            system_prompt="",
            workspace_dir=workspace,
        )
        agent.max_agent_loops = 3
        return agent

    @staticmethod
    def _current_task_image_urls(messages):
        task = next(
            message for message in messages
            if message.get("name") == AgentConfig.CURRENT_TASK_NAME
        )
        content = task.get("content")
        if not isinstance(content, list):
            return []
        urls = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image_url":
                urls.append(str((block.get("image_url") or {}).get("url") or ""))
        return urls

    def test_agent_init_passes_message_storage_to_memory_handler(self):
        captured = {}

        class CapturingMemoryHandler:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def get_recent_context(self):
                return ""

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("xagent.core.agent.MemoryHandler", CapturingMemoryHandler):
                agent = Agent(
                    client=object(),
                    workspace=tmpdir,
                )

        self.assertIs(captured["message_storage"], agent.message_storage)

    async def test_agent_turn_uses_nonblocking_working_context_snapshot(self):
        class SnapshotCompactor:
            def __init__(self):
                self.view_calls = 0
                self.ensure_calls = 0

            async def view_for_turn(self):
                self.view_calls += 1
                return WorkingContextView(
                    summary="last completed summary",
                    covers_through_cursor=7,
                )

            async def ensure_fresh(self):
                self.ensure_calls += 1
                raise AssertionError("foreground turn must not await compaction")

        agent = Agent.__new__(Agent)
        compactor = SnapshotCompactor()
        agent.working_context_compactor = compactor

        view = await Agent._working_context_for_turn(agent)

        self.assertEqual(view.summary, "last completed summary")
        self.assertEqual(view.covers_through_cursor, 7)
        self.assertEqual(compactor.view_calls, 1)
        self.assertEqual(compactor.ensure_calls, 0)

    async def test_working_context_failure_returns_empty_view_without_legacy_fallbacks(self):
        compactor = SimpleNamespace(view_for_turn=AsyncMock(side_effect=OSError("unreadable")),
                                   current_view=AsyncMock(), current_summary=AsyncMock(), ensure_fresh=AsyncMock())
        agent = Agent.__new__(Agent)
        agent.working_context_compactor = compactor
        self.assertEqual(await Agent._working_context_for_turn(agent), WorkingContextView())
        compactor.current_view.assert_not_called()
        compactor.current_summary.assert_not_called()
        compactor.ensure_fresh.assert_not_called()

    async def test_participation_rejects_coerced_types_and_unrecognized_fields(self):
        for payload in ('{"should_reply": "false"}', '{"should_reply": "true"}',
                        '{"should_reply": 1}', '{"should_reply": null}', '{}',
                        '{"should_reply": true, "reason": 123}',
                        '{"should_reply": true, "addressing": ["1"]}',
                        'Some prose {"should_reply": true}'):
            with self.subTest(payload=payload):
                client = CapturingModelClient([(ReplyType.SIMPLE_REPLY, payload)])
                agent = self._build_agent(storage=InMemoryMessageStorage(), model_client=client)
                result = await Agent.decide_participation(agent, context="room")
                self.assertFalse(result.should_reply)
        decision = Agent._parse_participation_decision('```json\n{"should_reply": false, "reason": "between others"}\n```')
        self.assertFalse(decision.should_reply)
        self.assertEqual(decision.reason, "between others")

    async def test_decide_participation_returns_structured_decision_without_storing_event(self):
        storage = InMemoryMessageStorage([
            Message(
                role=RoleType.ENVIRONMENT,
                type=MessageType.CONTEXT_EVENT,
                content="Earlier ambient context",
                timestamp=1710000000.0,
            )
        ])
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, '{"should_reply": true, "reason": "can unblock the room"}'),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)

        decision = await Agent.decide_participation(
            agent,
            context="[room context]\nroom_id: oc_group\n\nAlice 2026-06-18 10:00: should we ship?\n[/room context]",
            source="weixin",
            event_type="group_message",
        )

        self.assertTrue(decision.should_reply)
        self.assertEqual(decision.reason, "can unblock the room")
        self.assertEqual(len(storage.messages), 1)
        self.assertEqual(len(model_client.calls[0]), 1)
        self.assertEqual("participation_decision", model_client.calls[0][0]["name"])
        self.assertIn("should we ship?", model_client.calls[0][0]["content"])
        self.assertIn("Return JSON only", model_client.calls[0][0]["content"])

    async def test_decide_participation_defaults_to_silence_on_invalid_model_output(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "I would probably wait."),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)

        decision = await Agent.decide_participation(
            agent,
            context="ambient group message",
            source="weixin",
            event_type="group_message",
        )

        self.assertFalse(decision.should_reply)
        self.assertIsNone(decision.reason)

    async def test_efficiency_metrics_cover_non_memory_tools_without_caching(self):
        from collections import deque
        client = CapturingModelClient([
            (ReplyType.TOOL_CALL, [FakeToolCall("lookup", '{"b":2,"a":"private-419"}')]),
            (ReplyType.TOOL_CALL, [FakeToolCall("lookup", '{"a":"private-419", "b": 2}', "call-2")]),
            (ReplyType.SIMPLE_REPLY, "Done"),
        ])
        agent = self._build_agent(InMemoryMessageStorage(), client)
        agent.context_reports = deque()
        with self.assertLogs("xagent.core.context.diagnostics", level="INFO") as logs:
            self.assertEqual(await Agent.chat(agent, user_message="lookup", user_id="bob"), "Done")
        report = agent.context_reports[0]
        self.assertEqual(len(report["model_ms"]), 3)
        self.assertGreaterEqual(report["first_text_ms"], 0)
        self.assertEqual(report["tool_calls"], 2)
        self.assertEqual(report["repeat_calls"], 1)
        self.assertEqual(report["tool_chars"], 2 * len("lookup result"))
        self.assertEqual(len(agent.tool_executor.seen_input_messages), 2)
        for secret in ("private-419", "lookup result"):
            self.assertNotIn(secret, str(report) + str(logs.output))

    async def test_chat_keeps_tool_messages_transient_inside_loop(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([
            (ReplyType.TOOL_CALL, [FakeToolCall()]),
            (ReplyType.SIMPLE_REPLY, "Done"),
        ])
        tool_executor = FakeToolExecutor()
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            tool_executor=tool_executor,
        )

        agent.recent_messages = 10
        agent.max_agent_loops = 3
        result = await Agent.chat(
            agent,
            user_message="Run the lookup and summarize it",
            user_id="bob",

        )

        self.assertEqual(result, "Done")
        self.assertEqual(len(model_client.calls), 2)
        first_call_messages = model_client.calls[0]
        second_call_messages = model_client.calls[1]
        self.assertEqual(
            [message["name"] for message in first_call_messages if "name" in message],
            [AgentConfig.RECENT_EXPERIENCE_NAME, AgentConfig.CURRENT_TASK_NAME],
        )
        self.assertEqual(model_client.instructions_calls[0][0]["name"], AgentConfig.CORE_INTERACTION_RULES_NAME)
        self.assertEqual(second_call_messages[2]["role"], "assistant")
        self.assertEqual(second_call_messages[2]["tool_calls"][0]["function"]["name"], "lookup")
        self.assertEqual(second_call_messages[3]["role"], "tool")
        self.assertEqual(second_call_messages[3]["tool_call_id"], "call-1")
        self.assertEqual(
            [message.role for message in storage.messages],
            [RoleType.USER, RoleType.ASSISTANT],
        )

    async def test_chat_routes_image_input_as_attachment_for_non_vision_provider(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_dir = Path(tmpdir).resolve()
            storage = InMemoryMessageStorage()
            model_client = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "processed")])
            agent = self._build_agent(storage=storage, model_client=model_client)
            agent.supports_vision = False
            agent.workspace_dir = workspace_dir
            agent.message_handler = MessageHandler(
                message_storage=storage,
                system_prompt="",
                workspace_dir=workspace_dir,
            )

            result = await Agent.chat(
                agent,
                user_message="Please rotate this image 90 degrees",
                user_id="alice",
                image_source="data:image/png;base64,iVBORw0KGgo=",
    
            )

            self.assertEqual(result, "processed")
            self.assertEqual(len(model_client.calls), 1)
            input_messages = model_client.calls[0]
            self.assertNotIn("image_url", repr(input_messages))
            recent_experience = next(
                message for message in input_messages
                if message.get("name") == AgentConfig.RECENT_EXPERIENCE_NAME
            )
            self.assertIn("/api/workspace/blob?path=assets%2Finbound%2Flocal%2Fimages%2F", recent_experience["content"])
            self.assertIn("path: assets/inbound/local/images/", recent_experience["content"])
            current_task = next(
                message for message in input_messages
                if message.get("name") == AgentConfig.CURRENT_TASK_NAME
            )
            self.assertIsInstance(current_task["content"], str)

            stored_messages = await storage.get_messages(10)
            self.assertEqual(len(stored_messages), 2)
            self.assertIn("Attached files:", stored_messages[0].content)
            attachment = stored_messages[0].metadata["attachments"][0]
            self.assertEqual(attachment["kind"], "image")
            self.assertTrue(attachment["path"].startswith("assets/inbound/local/images/"))
            self.assertTrue((workspace_dir / attachment["path"]).is_file())

    async def test_explicit_update_precedes_work_and_replays_once(self):
        for stream in (True, False):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as tmp:
                storage = InMemoryMessageStorage()
                model = CapturingStreamingModelClient([
                    [ModelStreamEvent(type="delta", delta="private"),
                     ModelStreamEvent(type="tool_calls", tool_calls=[
                         ChatToolCall("work", "lookup", "{}"),
                         ChatToolCall("note", "send_update", '{"text":"Checking."}'),
                     ])],
                    [ModelStreamEvent(type="delta", delta="Done.")],
                ])
                lookup = AsyncMock(return_value="result")
                lookup.tool_spec = {"type": "function", "function": {"name": "lookup"}}
                agent = self._vision_agent(Path(tmp), storage, model, [lookup])
                opts = dict(user_message="Check", user_id="bob", stream=stream, event_id="check")
                events = agent.chat_events(**opts)
                self.assertEqual((await anext(events))["type"], "accepted")
                self.assertEqual((await anext(events))["type"], "message_start")
                update = await anext(events)
                self.assertEqual((update["type"], update["phase"], update["content"]),
                                 ("message_done", "preface", "Checking."))
                lookup.assert_not_awaited()
                remaining = [e async for e in events]
                lookup.assert_awaited_once()
                self.assertEqual([e["name"] for e in remaining if e["type"] == "tool_call"], ["lookup"])
                self.assertEqual(remaining[-2]["content"], "Done.")
                self.assertEqual([m.content for m in storage.messages], ["Check", "Checking.", "Done."])
                self.assertEqual([m["tool_call_id"] for m in model.calls[1] if m.get("role") == "tool"],
                                 ["work", "note"])
                self.assertEqual([e async for e in agent.chat_events(**opts)], [update, *remaining[-2:]])
                self.assertEqual(len(model.calls), 2)

    async def test_update_can_continue_without_work_then_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = InMemoryMessageStorage()
            model = CapturingStreamingModelClient([
                [ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall("note", "send_update", '{"text":"One moment."}')])],
                [ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall("end", "finish_without_reply", "{}")])],
            ])
            agent = self._vision_agent(Path(tmp), storage, model, [])
            events = [e async for e in agent.chat_events("Check", user_id="alice", stream=True)]
            self.assertEqual([e["type"] for e in events], ["accepted", "message_start", "message_done", "done"])
            self.assertEqual(events[-1]["output"], "reply")
            self.assertEqual([m.content for m in storage.messages], ["Check", "One moment."])
            self.assertEqual(
                next(message for message in model.calls[1] if message.get("tool_call_id"))[
                    "tool_call_id"
                ],
                "note",
            )

    async def test_turn_clock_refreshes_without_speaking_or_polluting_history(self):
        storage = InMemoryMessageStorage()
        snapshots = []
        clocks = []

        async def decide(messages, **kwargs):
            task = next(m for m in messages if m.get("name") == AgentConfig.CURRENT_TASK_NAME)
            snapshots.append(task["content"])
            clocks.append(next(
                m["content"] for m in messages
                if m.get("role") == "user" and "<turn_context>" in m.get("content", "")
            ))
            if len(snapshots) == 1:
                now.return_value = 128.9
                yield ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("a", "lookup", "{}")])
            elif len(snapshots) == 2:
                now.return_value = 130.2
                yield ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall("b", "send_update", '{"text":"Found it."}')])
            else:
                yield ModelStreamEvent(type="text", delta="Done.")

        agent = self._build_agent(storage, SimpleNamespace(model_turn_events=decide))
        with patch("xagent.core.agent.TurnClock", return_value=TurnClock(100)), \
                patch("xagent.core.context.diagnostics.monotonic", return_value=102.5) as now:
            events = []
            async for event in agent.chat_events("Check", user_id="alice", stream=True):
                events.append(event)
                if event.get("content") == "Found it.":
                    now.return_value = 156.5
        self.assertEqual(len(snapshots), 3)
        for text in snapshots:
            self.assertNotIn("<turn_context>", text)
        for iteration, (text, elapsed, since) in enumerate(zip(clocks, [2, 28, 56], ["none", "none", "26"]), 1):
            self.assertEqual(text.count("<turn_context>"), 1)
            self.assertIn(f"<iteration>{iteration}</iteration>", text)
            self.assertIn(f"<elapsed_seconds>{elapsed}</elapsed_seconds>", text)
            self.assertIn(f"<last_update_seconds_ago>{since}</last_update_seconds_ago>", text)
            self.assertIn(f"<last_user_message_seconds_ago>{elapsed}</last_user_message_seconds_ago>", text)
        self.assertEqual([m.content for m in storage.messages], ["Check", "Found it.", "Done."])
        self.assertNotIn("<turn_context>", repr(events))

    async def test_followup_clock_counts_from_latest_arrival_without_forcing_an_update(self):
        storage = InMemoryMessageStorage()
        snapshots = []
        clocks = []

        async def decide(messages, **kwargs):
            snapshots.append(next(m["content"] for m in messages if m.get("name") == AgentConfig.CURRENT_TASK_NAME))
            clocks.append(next(
                m["content"] for m in messages
                if m.get("role") == "user" and "<turn_context>" in m.get("content", "")
            ))
            if len(snapshots) == 1:
                now.return_value = 103
                yield ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall("note", "send_update", '{"text":"Drawing."}')])
            elif len(snapshots) == 2:
                for arrival, text in [(115, "Use blue"), (119, "Pixel style")]:
                    now.return_value = arrival
                    self.assertTrue(await agent.steer(agent.inbox.current_turn_id, text, user_id="alice", channel="api"))
                now.return_value = 131
                yield ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("a", "lookup", "{}")])
            else:
                now.return_value = 135
                yield ModelStreamEvent(type="text", delta="Done.")

        agent = self._build_agent(storage, SimpleNamespace(model_turn_events=decide))
        with patch("xagent.core.agent.TurnClock", return_value=TurnClock(100)), \
                patch("xagent.core.context.diagnostics.monotonic", return_value=100) as now, \
                patch("xagent.core.inbox.time", SimpleNamespace(monotonic=now)):
            events = [e async for e in agent.chat_events("Draw", user_id="alice", channel="api")]
        self.assertEqual(len(snapshots), 3)
        self.assertIn("<iteration>3</iteration>", clocks[-1])
        self.assertIn("<elapsed_seconds>31</elapsed_seconds>", clocks[-1])
        self.assertIn("<last_update_seconds_ago>28</last_update_seconds_ago>", clocks[-1])
        self.assertIn("<last_user_message_seconds_ago>12</last_user_message_seconds_ago>", clocks[-1])
        self.assertEqual([e["content"] for e in events if e["type"] == "message_done"], ["Drawing.", "Done."])
        self.assertEqual([m.content for m in storage.messages], ["Draw", "Drawing.", "Use blue", "Pixel style", "Done."])

    def test_turn_clock_preserves_original_image_blocks(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}
        task = {"name": AgentConfig.CURRENT_TASK_NAME, "content": [{"type": "text", "text": "Task"}, image]}
        updated = MessageHandler.with_turn_context([task], " clock")
        self.assertEqual(updated[0], task)
        self.assertEqual(updated[-1], {"role": "system", "content": " clock"})
        self.assertEqual(task["content"][0]["text"], "Task")
        self.assertEqual(updated[0]["content"][1], image)

    def test_turn_clock_uses_anthropic_user_tail(self):
        task = {"name": AgentConfig.CURRENT_TASK_NAME, "content": "Task"}
        updated = MessageHandler.with_turn_context([task], " clock", role="user")
        self.assertEqual(updated[0], task)
        self.assertEqual(updated[-1], {"role": "user", "content": " clock"})

    async def test_scheduled_turn_does_not_offer_updates(self):
        async def decide(tool_specs, **kwargs):
            names = [s["function"]["name"] for s in tool_specs]
            self.assertNotIn("send_update", names)
            self.assertNotIn("<turn_context>", repr(kwargs["messages"]))
            self.assertIn("finish_without_reply", names)
            yield ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])

        agent = self._build_agent(InMemoryMessageStorage(), SimpleNamespace(model_turn_events=decide))
        events = [e async for e in agent.chat_events("Check", user_id="alice", inbox_kind="scheduled_turn")]
        self.assertEqual(events[-1]["output"], "silent")

    async def test_invalid_update_blocks_siblings(self):
        note = ChatToolCall("note", "send_update", '{"text":"hello"}')
        for calls in ([ChatToolCall("n", "send_update", '{"text":"  "}')],
                      [ChatToolCall("n", "send_update", '{"text":"hi","to":"other"}')],
                      [note, note], [note, ChatToolCall("end", "finish_without_reply", "{}")]):
            model = CapturingStreamingModelClient([[ModelStreamEvent(type="tool_calls", tool_calls=[
                *calls, ChatToolCall("work", "lookup", "{}")])]])
            agent = self._build_agent(InMemoryMessageStorage(), model)
            events = [e async for e in agent.chat_events("Check", user_id="alice")]
            self.assertEqual([e["type"] for e in events], ["accepted", "error", "done"])
            self.assertFalse(agent.tool_executor.seen_input_messages)

    async def test_deltas_wait_for_tool_decision(self):
        storage = InMemoryMessageStorage()
        release_event = asyncio.Event()
        model_client = PausingStreamingModelClient(release_event)
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=FakeMemoryHandler(),
        )

        events = Agent.chat_events(
            agent,
            user_message="Stream this",
            user_id="bob",
            stream=True,

        ).__aiter__()

        accepted = await asyncio.wait_for(events.__anext__(), timeout=0.2)
        self.assertEqual(accepted["type"], "accepted")
        self.assertTrue(accepted["turn_id"])
        first = asyncio.create_task(anext(events))
        try:
            await asyncio.wait_for(model_client.paused.wait(), 1)
            self.assertFalse(first.done())
            self.assertEqual([m.role for m in storage.messages], [RoleType.USER])
        finally:
            release_event.set()
        self.assertEqual((await first)["type"], "message_start")
        remaining = [event async for event in events]
        self.assertEqual([e["delta"] for e in remaining if e["type"] == "message_delta"], ["Hel", "lo"])
        self.assertEqual(remaining[-2]["content"], "Hello")
        self.assertEqual(remaining[-1]["output"], "reply")
        self.assertEqual(model_client.stream_calls, [True])

    async def test_chat_stream_true_preserves_reply_chunks(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingStreamingModelClient([
            [
                ModelStreamEvent(type="delta", delta="Hel"),
                ModelStreamEvent(type="delta", delta="lo"),
            ],
        ])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=FakeMemoryHandler(),
        )

        from collections import deque
        agent.context_reports = deque()
        response = await Agent.chat(
            agent,
            user_message="Stream this",
            user_id="bob",
            stream=True,

        )

        collected = [chunk async for chunk in response]
        self.assertEqual(collected, ["Hel", "lo"])
        self.assertEqual(len(agent.context_reports[0]["model_ms"]), 1)
        self.assertEqual(agent.context_reports[0]["tool_calls"], 0)
        self.assertGreaterEqual(agent.context_reports[0]["first_text_ms"], 0)
        self.assertEqual(model_client.stream_calls, [True])
        self.assertEqual(storage.messages[-1].content, "Hello")

    async def test_chat_events_without_stream_emits_done_boundaries_only(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingStreamingModelClient([
            [
                ModelStreamEvent(type="text", delta="I will check."),
                ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall(call_id="call-1", name="lookup", arguments="{}")
                ]),
            ],
            [
                ModelStreamEvent(type="text", delta="We are in /tmp."),
            ],
        ])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            tool_executor=FakeToolExecutor(),
            memory_handler=FakeMemoryHandler(),
        )

        events = [
            event async for event in Agent.chat_events(
                agent,
                user_message="Where are we?",
                user_id="bob",
                stream=False,

            )
        ]

        self.assertNotIn("message_delta", [event["type"] for event in events])
        self.assertEqual(
            [(event["type"], event.get("phase"), event.get("content")) for event in events if event["type"] == "message_done"],
            [
                ("message_done", "final", "We are in /tmp."),
            ],
        )
        self.assertEqual(model_client.stream_calls, [False, False])

    async def test_finish_without_reply_after_work_commits_no_message_and_replays(self):
        finish = ModelStreamEvent(type="tool_calls", tool_calls=[
            ChatToolCall("finish", "finish_without_reply", "{}"),
        ])
        for stream in (True, False):
            with self.subTest(stream=stream):
                model = CapturingStreamingModelClient([
                    [ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("work", "lookup", "{}")])],
                    [ModelStreamEvent(type="delta", delta=" "), finish],
                ])
                storage = InMemoryMessageStorage()
                agent = self._build_agent(storage, model)
                options = dict(user_message="Only tell me when it changes.", channel="api",
                               user_id="alice", event_id="check", stream=stream)
                events = [e async for e in agent.chat_events(**options)]
                self.assertEqual([e["type"] for e in events], ["accepted", "tool_call", "tool_result", "done"])
                self.assertEqual(events[-1]["output"], "silent")
                self.assertEqual([m.role for m in storage.messages], [RoleType.USER])
                self.assertEqual(agent.memory_handler.experience_messages, storage.messages)
                self.assertEqual([e async for e in agent.chat_events(**options)], [events[-1]])
                self.assertEqual(len(agent.tool_executor.seen_input_messages), 1)
                self.assertEqual(len(model.calls), 2)
                self.assertEqual((await agent.turn_store.list_records())[0]["state"], "completed")

    async def test_finish_suppresses_streamed_tool_text(self):
        finish = ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])
        model = CapturingStreamingModelClient([[ModelStreamEvent(type="delta", delta="我去查一下"), finish]])
        storage = InMemoryMessageStorage()
        agent = self._build_agent(storage, model)
        options = dict(user_message="查查", user_id="alice", channel="api", event_id="preamble")
        events = [e async for e in agent.chat_events(**options, stream=True)]
        self.assertEqual([e["type"] for e in events], ["accepted", "done"])
        self.assertEqual(events[-1]["output"], "silent")
        self.assertEqual([m.content for m in storage.messages], ["查查"])
        from xagent.integrations.api.chat_service import collect_chat_response
        replay = await collect_chat_response(agent.chat_events(**options, stream=False))
        self.assertEqual(replay["reply"], "")
        self.assertEqual(len(model.calls), 1)

    async def test_non_stream_finish_without_reply_never_emits_text_preamble(self):
        finish = ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])
        model = CapturingStreamingModelClient([[
            ModelStreamEvent(type="delta", delta="查过了，不用多说。"), finish,
        ]])
        storage = InMemoryMessageStorage()
        agent = self._build_agent(storage, model)
        events = [e async for e in agent.chat_events(
            user_message="Check", user_id="alice", channel="weixin", stream=False)]
        self.assertEqual([e["type"] for e in events], ["accepted", "done"])
        self.assertEqual(events[-1]["output"], "silent")
        self.assertEqual([m.role for m in storage.messages], [RoleType.USER])

    async def test_scheduled_turn_preface_then_finish_without_reply_is_silent(self):
        from xagent.core.runtime.tasks import _scheduled_result
        model = CapturingStreamingModelClient([
            [
                ModelStreamEvent(type="text", delta="I will check."),
                ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("call-1", "lookup", "{}")]),
            ],
            [ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])],
        ])
        agent = self._build_agent(InMemoryMessageStorage(), model)
        context = ScheduledDeliveryContext(
            channel="weixin", user_id="alice", target={},
            metadata={"source": "scheduled_task", "task_id": "task-1"},
        )
        with scheduled_delivery_context(context):
            events = [e async for e in agent.chat_events(
                user_message="Check", user_id="alice", channel="weixin", stream=False)]
        self.assertEqual([e["phase"] for e in events if e["type"] == "message_done"], [])
        self.assertEqual(events[-1]["output"], "silent")

        async def replay():
            for event in events:
                yield event
        self.assertEqual(await _scheduled_result(replay()),
                         {"output": "silent", "content": "", "attachments": []})

    async def test_only_attachment_then_finish_without_reply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            (workspace / "report.txt").write_text("result")
            storage = InMemoryMessageStorage()
            model = SnapshotModelClient([
                (ReplyType.TOOL_CALL, [FakeToolCall(name="send_file", arguments='{"path":"report.txt"}')]),
                (ReplyType.TOOL_CALL, [FakeToolCall(name="finish_without_reply", arguments="{}")]),
            ])
            agent = self._vision_agent(workspace, storage, model, [create_send_file_tool(workspace_dir=tmpdir)])
            opts = dict(user_message="Send just the file", user_id="alice", channel="weixin", event_id="report", stream=True)
            events = [e async for e in agent.chat_events(**opts)]
            messages = [e for e in events if e["type"] == "message_done"]
            self.assertEqual([m["content"] for m in messages], [""])
            self.assertFalse(any(e["type"] == "message_delta" for e in events))
            self.assertEqual([a["path"] for a in messages[0]["attachments"]], ["report.txt"])
            self.assertEqual(events[-1]["output"], "reply")
            replay = [e async for e in agent.chat_events(**opts)]
            self.assertEqual(replay, [*messages, events[-1]])
            self.assertEqual(len(storage.messages), 2)
            self.assertEqual(len(model.calls), 2)

    async def test_mixed_finish_call_cannot_execute_sibling_tool(self):
        model = CapturingStreamingModelClient([[ModelStreamEvent(type="tool_calls", tool_calls=[
            ChatToolCall("work", "lookup", "{}"), ChatToolCall("end", "finish_without_reply", "{}"),
        ])]])
        agent = self._build_agent(InMemoryMessageStorage(), model)
        events = [e async for e in agent.chat_events("Check", user_id="alice")]
        self.assertEqual([e["type"] for e in events], ["accepted", "error", "done"])
        self.assertNotIn("output", events[-1])
        self.assertEqual(len(agent.tool_executor.seen_input_messages), 0)

    async def test_accepted_followup_preempts_silence_at_last_iteration(self):
        waiting, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def decide(messages, tool_specs, **options):
            calls.append(copy.deepcopy(messages))
            if len(calls) == 1:
                self.assertIn("finish_without_reply", [s["function"]["name"] for s in tool_specs])
                waiting.set()
                await release.wait()
                yield ModelStreamEvent(type="tool_calls", tool_calls=[ChatToolCall("end", "finish_without_reply", "{}")])
            else:
                yield ModelStreamEvent(type="text", delta="The count is 7.")

        storage = InMemoryMessageStorage()
        agent = self._build_agent(storage, SimpleNamespace(model_turn_events=decide))
        async def send(text):
            return [e async for e in agent.chat_events(text, user_id="alice", channel="api", stream=True, max_agent_loops=1)]

        first = asyncio.create_task(send("No need to report."))
        await asyncio.wait_for(waiting.wait(), 1)
        try:
            followup = await asyncio.wait_for(send("Actually, tell me the count."), 1)
        finally:
            release.set()
        events = await asyncio.wait_for(first, 1)
        self.assertEqual(followup[0]["type"], "steered")
        self.assertEqual(events[-1]["turn_id"], followup[0]["turn_id"])
        self.assertIn("Actually, tell me the count.", repr(calls[1]))
        self.assertEqual([e["content"] for e in events if e["type"] == "message_done"], ["The count is 7."])
        self.assertEqual([e["delta"] for e in events if e["type"] == "message_delta"], ["The count is 7."])
        self.assertEqual(events[-1]["output"], "reply")
        self.assertEqual([m.role for m in storage.messages], [RoleType.USER, RoleType.USER, RoleType.ASSISTANT])

    async def test_model_error_at_last_iteration_drains_accepted_followup_once(self):
        storage = InMemoryMessageStorage()
        calls = []

        async def decide(messages, **kwargs):
            calls.append(copy.deepcopy(messages))
            if len(calls) == 1:
                self.assertTrue(await agent.steer(agent.inbox.current_turn_id, "Count them", channel="api", user_id="alice"))
                yield ModelStreamEvent(type="error", error="model unavailable")
            else:
                yield ModelStreamEvent(type="text", delta="7")

        agent = self._build_agent(storage, SimpleNamespace(model_turn_events=decide))
        events = [e async for e in agent.chat_events("Check", user_id="alice", channel="api", max_agent_loops=1)]
        self.assertEqual(len(calls), 2)
        self.assertIn("Count them", repr(calls[1]))
        self.assertEqual([e["content"] for e in events if e["type"] == "message_done"], ["7"])
        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        self.assertNotIn("output", events[-1])

    async def test_chat_events_includes_tool_attachments_on_done_event(self):
        storage = InMemoryMessageStorage()
        attachment = {
            "kind": "image",
            "path": "assets/generated/images/result.png",
            "blob_url": "/api/workspace/blob?path=assets%2Fgenerated%2Fimages%2Fresult.png",
            "mime_type": "image/png",
            "file_name": "result.png",
            "caption": "Processed",
        }
        tool_result = ToolDisplayResult(
            content="",
            description="[Artifact attached by tool `send_file` and displayed to user.]",
            attachments=[attachment],
        )
        model_client = CapturingStreamingModelClient([
            [
                ModelStreamEvent(type="tool_calls", tool_calls=[
                    ChatToolCall(call_id="call-1", name="send_file", arguments="{}")
                ]),
            ],
            [ModelStreamEvent(type="text", delta="The processed image is ready.")],
        ])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            tool_executor=FakeAttachmentToolExecutor(tool_result),
            memory_handler=FakeMemoryHandler(),
        )

        events = [
            event async for event in Agent.chat_events(
                agent,
                user_message="send the image",
                user_id="bob",
                stream=False,

            )
        ]

        done_events = [event for event in events if event["type"] == "message_done"]
        self.assertEqual(len(done_events), 2)
        self.assertEqual(done_events[0]["content"], tool_result.content)
        self.assertEqual(done_events[0]["attachments"], [attachment])
        self.assertEqual(done_events[1]["content"], "The processed image is ready.")
        self.assertNotIn("attachments", done_events[1])
        self.assertEqual(storage.messages[-2].content, "")
        self.assertIn(attachment["path"], storage.messages[-2].to_experience_record()["content"])
        self.assertEqual(storage.messages[-2].metadata["attachments"], [attachment])
        self.assertEqual(storage.messages[-1].content, "The processed image is ready.")
        self.assertEqual(len(model_client.calls), 2)
        self.assertEqual([event["type"] for event in events].count("done"), 1)

    async def test_chat_wraps_turn_in_observability_context(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "Traced answer"),
        ])
        observability = FakeObservabilityRuntime()
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            observability=observability,
        )

        result = await Agent.chat(
            agent,
            user_message="trace this",
            user_id="alice",
        )

        self.assertEqual(result, "Traced answer")
        self.assertTrue(observability.entered)
        self.assertTrue(observability.exited)
        self.assertEqual(observability.turn_kwargs["user_id"], "alice")
        self.assertEqual(observability.turn_kwargs["session_id"], "local:alice")
        self.assertEqual(observability.turn_kwargs["channel"], "local")
        self.assertEqual(observability.turn_kwargs["model"], AgentConfig.DEFAULT_MODEL)
        self.assertFalse(observability.turn_kwargs["stream"])

    async def test_chat_observability_session_uses_channel_and_room(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "ok"),
        ])
        observability = FakeObservabilityRuntime()
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            observability=observability,
        )

        await Agent.chat(
            agent,
            user_message="hello",
            user_id="alice",
            channel="weixin",
            room_name="group-1",
        )

        self.assertEqual(observability.turn_kwargs["channel"], "weixin")
        self.assertEqual(observability.turn_kwargs["session_id"], "weixin:group-1")


    async def test_chat_events_inherits_channel_and_source_from_delivery_context(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "done")])
        agent = self._build_agent(storage=storage, model_client=model_client)
        context = ScheduledDeliveryContext(
            channel="api",
            user_id="web_user",
            target={"user_id": "web_user"},
            metadata={"source": "scheduled_task", "task_id": "task-1"},
        )

        with scheduled_delivery_context(context):
            events = [
                event
                async for event in Agent.chat_events(
                    agent,
                    user_message="This scheduled task is now due.",
                    user_id="web_user",
                    stream=False,
                )
            ]

        self.assertTrue(any(event.get("type") == "done" for event in events))
        self.assertEqual(len(storage.messages), 2)
        user_msg = storage.messages[0]
        assistant_msg = storage.messages[1]
        self.assertEqual(user_msg.role, RoleType.USER)
        self.assertEqual(user_msg.channel, "api")
        self.assertEqual(user_msg.metadata.get("source"), "scheduled_task")
        self.assertEqual(user_msg.metadata.get("inbox_kind"), "scheduled_turn")
        self.assertEqual(assistant_msg.role, RoleType.ASSISTANT)
        self.assertEqual(assistant_msg.channel, "api")

    async def test_chat_events_persists_real_sender_name_not_platform_id(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "ok"),
            (ReplyType.SIMPLE_REPLY, "ok"),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)

        async for _event in Agent.chat_events(
            agent,
            user_message="早啊",
            user_id="ou_new",
            channel="weixin",
            sender_name="Alice",
            stream=False,
        ):
            pass

        self.assertEqual(storage.messages[0].metadata.get("sender_name"), "Alice")

        storage.messages.clear()
        async for _event in Agent.chat_events(
            agent,
            user_message="早啊",
            user_id="ou_new",
            channel="weixin",
            sender_name="ou_new",
            stream=False,
        ):
            pass

        self.assertNotIn("sender_name", storage.messages[0].metadata)

    async def test_chat_does_not_create_idle_tracking_file(self):
        storage = InMemoryMessageStorage()
        model_client = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "ok")])
        agent = self._build_agent(storage=storage, model_client=model_client)
        with tempfile.TemporaryDirectory() as tmpdir:
            agent.markdown_memory = SimpleNamespace(root=Path(tmpdir))
            idle_file = Path(tmpdir) / ".last_interaction"
            await Agent.chat(agent, user_message="hello", user_id="bob")
            self.assertFalse(idle_file.exists())

    async def test_observe_does_not_update_last_interaction_file(self):
        storage = InMemoryMessageStorage()
        memory_handler = FakeMemoryHandler()
        model_client = CapturingModelClient([])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=memory_handler,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            agent.markdown_memory = SimpleNamespace(root=Path(tmpdir))
            idle_file = Path(tmpdir) / ".last_interaction"
            idle_file.write_text(str(time.time() - 100), encoding="utf-8")
            before = float(idle_file.read_text(encoding="utf-8").strip())
            await Agent.observe(agent, context="test observation", source="test")
            after = float(idle_file.read_text(encoding="utf-8").strip())
            self.assertEqual(after, before)



    async def test_addressed_feishu_turn_separates_personal_and_shared_context(self):
        from collections import deque
        from xagent.integrations.feishu.adapter import FeishuAdapter
        from xagent.components.message import MessageStorage
        from xagent.components.memory import RelationshipStore, RelationshipCard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "ok")])
            agent = self._build_agent(MessageStorage(str(root / "history.db")), model)
            store = RelationshipStore(str(root / "relationships"))
            agent.relationship_store = agent.memory_handler.relationship_store = store
            agent.context_reports = deque()
            await store.write_card(RelationshipCard(key="feishu:cli_test:ou", body="PRIVATE-747"))
            (store.root / "room_profiles.json").write_text(
                '{"feishu:cli_test":{"oc":{"feishu:cli_test:ou":["SHARED-745"]}}}')
            adapter = FeishuAdapter(agent, {"app_id": "cli_test"}, root)
            adapter._send = AsyncMock()
            await adapter._handle_message(dict(group=True, chat_id="oc", thread_id="", user_id="ou",
                                               message_id="om", text="我是谁", sender_name="林", mentioned_bot=True))
            self.assertIn("SHARED-745", repr(model.calls))
            self.assertIn("PRIVATE-747", repr(model.calls))
            self.assertIn("private_background", repr(model.calls))
            self.assertNotIn("PRIVATE-747", repr(agent.context_reports))
            self.assertNotIn("PRIVATE-747", repr(adapter._send.await_args_list))
            self.assertTrue(agent.context_reports[0]["room_card"])

    async def test_room_scoped_turn_uses_only_the_supplied_room_context(self):
        storage = InMemoryMessageStorage([Message.create("private exchange", role=RoleType.USER, sender_id="alice")])
        model_client = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "group answer")])
        agent = self._build_agent(storage=storage, model_client=model_client)
        agent.memory_handler.get_recent_context = AsyncMock(return_value="private diary")
        events = [event async for event in agent.chat_events(
            user_message="group question", user_id="alice", room_name="room-1", channel="test-channel",
            channel_instructions="this group transcript",
            extra_message_metadata={"room_scoped": True, "room_display_name": "Garden",
                                    "event_namespace": "test-channel:account"},
        )]
        self.assertIn("message_done", [event["type"] for event in events])
        prompt = repr(model_client.calls[0])
        self.assertIn("group question", prompt)
        self.assertIn("this group transcript", prompt)
        self.assertEqual(storage.messages[-1].metadata.get("room_display_name"), "Garden")
        self.assertEqual(storage.messages[-1].metadata.get("event_namespace"), "test-channel:account")
        self.assertNotIn("private exchange", prompt)
        agent.memory_handler.get_recent_context.assert_not_called()

    async def test_dynamic_context_overflow_stops_before_provider(self):
        client = CapturingModelClient([])
        agent = self._build_agent(InMemoryMessageStorage(), client)
        with patch.dict("os.environ", XAGENT_CONTEXT_LIMIT="1"):
            events = [event async for event in agent.chat_events(user_message="hello", user_id="alice")]
        self.assertEqual(client.calls, [])
        self.assertIn("context budget", str(events))
        self.assertEqual(events[-1]["type"], "done")

    async def test_chat_caps_history_before_loading_messages(self):
        storage = InMemoryMessageStorage([
            Message.create(f"old-{index:02d}", role=RoleType.USER, sender_id="alice")
            for index in range(50)
        ])
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "Final answer"),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)

        agent.max_agent_loops = 2
        result = await Agent.chat(
            agent,
            user_message="latest request",
            user_id="alice",

        )

        self.assertEqual(result, "Final answer")
        self.assertEqual(
            storage.last_count,
            AgentConfig.history_fetch_depth(AgentConfig.DEFAULT_RECENT_MESSAGES),
        )
        transcript = next(
            message for message in model_client.calls[0]
            if message["name"] == AgentConfig.RECENT_EXPERIENCE_NAME
        )["content"]
        self.assertNotIn("old-00", transcript)
        self.assertNotIn("old-10", transcript)
        self.assertIn("old-49", transcript)
        self.assertIn("latest request", transcript)

    async def test_chat_respects_explicit_recent_messages(self):
        storage = InMemoryMessageStorage([
            Message.create(f"old-{index:02d}", role=RoleType.USER, sender_id="alice")
            for index in range(50)
        ])
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "Final answer"),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)
        agent.recent_messages = 15
        agent.max_agent_loops = 2

        result = await Agent.chat(
            agent,
            user_message="latest request",
            user_id="alice",

        )

        self.assertEqual(result, "Final answer")
        self.assertEqual(storage.last_count, AgentConfig.history_fetch_depth(15))
        transcript = next(
            message for message in model_client.calls[0]
            if message["name"] == AgentConfig.RECENT_EXPERIENCE_NAME
        )["content"]
        self.assertIn("old-36", transcript)
        self.assertNotIn("old-35", transcript)
        self.assertIn("old-49", transcript)
        self.assertIn("latest request", transcript)

    async def test_chat_fills_hot_window_when_observations_are_dense(self):
        """Fetch depth must exceed the hot window so observations cannot starve it."""
        messages = []
        for index in range(40):
            messages.append(
                Message(
                    role=RoleType.ENVIRONMENT,
                    type=MessageType.CONTEXT_EVENT,
                    content=f"ambient-{index:02d}",
                    sender_id="sensor",
                    metadata={"event_type": "observation"},
                )
            )
            messages.append(
                Message.create(f"talk-{index:02d}", role=RoleType.USER, sender_id="alice")
            )
        storage = InMemoryMessageStorage(messages)
        model_client = CapturingModelClient([
            (ReplyType.SIMPLE_REPLY, "Final answer"),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)
        agent.recent_messages = 10
        agent.max_agent_loops = 2

        result = await Agent.chat(
            agent,
            user_message="latest request",
            user_id="alice",
        )

        self.assertEqual(result, "Final answer")
        self.assertEqual(storage.last_count, AgentConfig.history_fetch_depth(10))
        transcript = next(
            message for message in model_client.calls[0]
            if message["name"] == AgentConfig.RECENT_EXPERIENCE_NAME
        )["content"]
        # Hot window keeps 10 conversation messages; denser observations must not
        # collapse that to a handful of ambient-only rows.
        self.assertIn("talk-31", transcript)
        self.assertNotIn("talk-30", transcript)
        self.assertIn("talk-39", transcript)
        self.assertIn("latest request", transcript)

    async def test_chat_hides_model_error_event_from_user(self):
        storage = InMemoryMessageStorage()
        error_payload = ModelErrorEvent(
            code="model_call_failed",
            message="Model call failed.",
            details="provider rejected messages",
        )
        model_client = CapturingModelClient([
            (ReplyType.ERROR, error_payload),
            (ReplyType.ERROR, error_payload),
        ])
        agent = self._build_agent(storage=storage, model_client=model_client)

        agent.max_agent_loops = 1

        events = []
        async for event in Agent.chat_events(
            agent,
            user_message="hello",
            user_id="alice",
        ):
            events.append(event)

        error_events = [event for event in events if event.get("type") == "error"]
        self.assertEqual(len(error_events), 1)
        error_event = error_events[0]
        self.assertEqual(error_event["error_code"], "model_unavailable")
        self.assertIn("error_id=", error_event["error"])
        self.assertEqual(error_event["error_id"], error_event["error"].rsplit("error_id=", 1)[-1].rstrip(")"))
        self.assertNotIn("provider rejected messages", error_event["error"])
        self.assertNotIn("details", error_event)

        result = await Agent.chat(
            agent,
            user_message="hello again",
            user_id="alice",
        )
        self.assertIn("error_id=", result)
        self.assertIn("Model request failed", result)
        self.assertNotIn("provider rejected messages", result)

        stored_messages = await storage.get_messages(10)
        self.assertEqual(len(stored_messages), 2)
        self.assertEqual(stored_messages[0].content, "hello")
        self.assertEqual(stored_messages[1].content, "hello again")

    async def test_observe_ingests_event_without_calling_model(self):
        storage = InMemoryMessageStorage()
        memory_handler = FakeMemoryHandler()
        model_client = CapturingModelClient([])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=memory_handler,
        )

        result = await Agent.observe(
            agent,
            context="看到有人靠近门口。",
            source="camera",
            event_type="presence",
        )

        self.assertFalse(result.replied)
        self.assertIsNone(result.reply)
        self.assertEqual(len(storage.messages), 1)
        self.assertEqual(storage.messages[0].type, MessageType.CONTEXT_EVENT)
        self.assertEqual(storage.messages[0].metadata["source"], "camera")
        self.assertEqual(storage.messages[0].metadata["event_type"], "presence")
        self.assertEqual(model_client.calls, [])
        self.assertEqual(memory_handler.experience_messages, [storage.messages[0]])

    async def test_observe_stores_ingested_history_recap(self):
        storage = InMemoryMessageStorage()
        memory_handler = FakeMemoryHandler()
        model_client = CapturingModelClient([])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=memory_handler,
        )

        result = await Agent.observe(
            agent,
            context="预拉取的群历史 recap。",
            source="weixin",
            event_type="history_recap",
        )

        self.assertFalse(result.replied)
        self.assertIsNone(result.reply)
        self.assertEqual(len(storage.messages), 1)
        self.assertEqual(storage.messages[0].type, MessageType.CONTEXT_EVENT)
        self.assertEqual(model_client.calls, [])
        self.assertEqual(memory_handler.experience_messages, [storage.messages[0]])

    async def test_observe_preserves_overheard_attribution_in_metadata(self):
        storage = InMemoryMessageStorage()
        memory_handler = FakeMemoryHandler()
        model_client = CapturingModelClient([])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=memory_handler,
        )

        result = await Agent.observe(
            agent,
            context="Bob 说活动可能要提前开始。",
            source="microphone",
            event_type="overheard_speech",
            metadata={"speaker_id": "bob", "addressed_to_agent": False},
        )

        self.assertFalse(result.replied)
        self.assertIsNone(result.reply)
        self.assertEqual([message.role for message in storage.messages], [RoleType.ENVIRONMENT])
        self.assertIsNone(storage.messages[0].sender_id)
        self.assertEqual(storage.messages[0].metadata["speaker_id"], "bob")
        self.assertEqual(model_client.calls, [])
        self.assertEqual(memory_handler.experience_messages, storage.messages)

    async def test_observe_prefers_stable_sender_id_over_display_name(self):
        storage = InMemoryMessageStorage()
        memory_handler = FakeMemoryHandler()
        model_client = CapturingModelClient([])
        agent = self._build_agent(
            storage=storage,
            model_client=model_client,
            memory_handler=memory_handler,
        )

        await Agent.observe(
            agent,
            context="Alice said hello in the group.",
            source="weixin",
            event_type="group_message",
            metadata={"sender_id": "ou_user", "sender_name": "Alice"},
        )

        self.assertEqual(storage.messages[0].sender_id, "ou_user")

    async def test_chat_events_injects_named_workspace_path_on_first_model_call(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            self._write_png(workspace / "assets" / "shot.png")
            storage = InMemoryMessageStorage()
            model_client = SnapshotModelClient([(ReplyType.SIMPLE_REPLY, "I can see the chart.")])
            agent = self._vision_agent(
                workspace,
                storage,
                model_client,
                [create_view_image_tool(workspace_dir=str(workspace))],
            )

            events = [
                event async for event in Agent.chat_events(
                    agent,
                    user_message="look at assets/shot.png",
                    user_id="alice",
                )
            ]

            self.assertEqual(len(model_client.calls), 1)
            urls = self._current_task_image_urls(model_client.calls[0])
            self.assertEqual(len(urls), 1)
            self.assertTrue(urls[0].startswith("data:image/"))
            self.assertTrue(any(
                event.get("type") == "message_done" and "chart" in str(event.get("content") or "")
                for event in events
            ))

    async def test_shell_images_are_visible_but_only_explicit_artifacts_are_delivered(self):
        from PIL import Image
        from xagent.tools.device_tool import create_device_tool

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            self._write_png(workspace / "chart.png")
            Image.new("RGB", (12, 8), "blue").save(workspace / "display.jpg")
            (workspace / "report.txt").write_text("private test data")
            service = SimpleNamespace(credentials=SimpleNamespace(digests={"mac-test": "paired"}))
            service.call = AsyncMock(return_value={
                "status": "success", "device_id": "mac-test", "data": {"state": "completed", "exit_code": 0},
                "attachments": [{"path": "chart.png", "mime_type": "image/png"},
                                {"path": "report.txt", "mime_type": "text/plain"},
                                {"path": "display.jpg", "mime_type": "image/jpeg"}],
            })
            params = dict(action="exec", attachments=["chart.png", "report.txt", "display.jpg"])
            args = dict(action="call", device_id="mac-test", capability="shell", params=params)
            client = SnapshotModelClient([
                (ReplyType.TOOL_CALL, [FakeToolCall("device", json.dumps(args), call_id="files")]),
                (ReplyType.TOOL_CALL, [FakeToolCall("send_file", '{"path":"report.txt"}', call_id="send")]),
                (ReplyType.SIMPLE_REPLY, "Done"),
            ])
            agent = self._vision_agent(workspace, InMemoryMessageStorage(), client, [
                create_device_tool(service), create_send_file_tool(workspace_dir=str(workspace)),
            ])
            events = [event async for event in agent.chat_events(user_message="Inspect images and send report", user_id="alice")]
            service.call.assert_awaited_once()
            self.assertEqual(service.call.await_args.args[0].params, params)
            self.assertEqual(len(client.calls), 3)
            for call in client.calls[1:]:
                images = self._current_task_image_urls(call)
                self.assertEqual(len(images), 2)
                self.assertTrue(images[-1].startswith("data:image/jpeg;"))
                self.assertNotIn("private test data", repr(call))
            sent = [a["path"] for e in events if e.get("type") == "message_done" for a in e.get("attachments", [])]
            self.assertEqual(sent, ["report.txt"])

    async def test_chat_events_view_image_opens_stored_file_on_followup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            self._write_png(workspace / "assets" / "shot.png")
            storage = InMemoryMessageStorage([
                Message.create(
                    "here is a screenshot\n\n![shot](/api/workspace/blob?path=assets/shot.png)",
                    role=RoleType.USER,
                    sender_id="alice",
                ),
                Message.create("Got it.", role=RoleType.ASSISTANT, sender_id="agent"),
            ])
            model_client = SnapshotModelClient([
                (ReplyType.TOOL_CALL, [FakeToolCall(
                    name="view_image",
                    arguments='{"path": "assets/shot.png"}',
                )]),
                (ReplyType.SIMPLE_REPLY, "The label says login."),
            ])
            agent = self._vision_agent(
                workspace,
                storage,
                model_client,
                [create_view_image_tool(workspace_dir=str(workspace))],
            )

            events = [
                event async for event in Agent.chat_events(
                    agent,
                    user_message="What does the label say?",
                    user_id="alice",
                )
            ]

            self.assertEqual(len(model_client.calls), 2)
            self.assertEqual(self._current_task_image_urls(model_client.calls[0]), [])
            second_urls = self._current_task_image_urls(model_client.calls[1])
            self.assertEqual(len(second_urls), 1)
            self.assertTrue(second_urls[0].startswith("data:image/"))
            self.assertTrue(any(
                event.get("type") == "tool_call" and event.get("name") == "view_image"
                for event in events
            ))
            done_contents = [
                str(event.get("content") or "")
                for event in events
                if event.get("type") == "message_done"
            ]
            self.assertTrue(any("The label says login." in content for content in done_contents))
            self.assertFalse(any("Image is now visible" in content for content in done_contents))
            self.assertFalse(any("login form" in content for content in done_contents))

    async def test_chat_events_send_file_does_not_put_pixels_on_the_model(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            self._write_png(workspace / "assets" / "shot.png")
            storage = InMemoryMessageStorage()
            model_client = SnapshotModelClient([
                (ReplyType.TOOL_CALL, [FakeToolCall(
                    name="send_file",
                    arguments='{"path": "assets/shot.png"}',
                )]),
                (ReplyType.SIMPLE_REPLY, "Here is the screenshot."),
            ])
            agent = self._vision_agent(
                workspace,
                storage,
                model_client,
                [create_send_file_tool(workspace_dir=str(workspace))],
            )

            events = [
                event async for event in Agent.chat_events(
                    agent,
                    user_message="send me that screenshot",
                    user_id="alice",
                )
            ]

            self.assertEqual(len(model_client.calls), 2)
            self.assertTrue(all(self._current_task_image_urls(call) == [] for call in model_client.calls))
            done = next(event for event in events if event.get("type") == "message_done")
            self.assertTrue(done.get("attachments"))
            self.assertEqual(done["attachments"][0]["path"], "assets/shot.png")
            self.assertNotIn("image_url", repr(model_client.calls[0]))

    async def test_chat_events_describes_image_after_delivery_and_replays_completed_turn(self):
        for stream in (False, True):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as tmpdir:
                workspace = Path(tmpdir).resolve()
                self._write_png(workspace / "assets" / "shot.png")
                storage = InMemoryMessageStorage()
                model_client = SnapshotModelClient([
                    (ReplyType.TOOL_CALL, [FakeToolCall(
                        name="view_image", call_id="view", arguments='{"path": "assets/shot.png"}',
                    )]),
                    (ReplyType.TOOL_CALL, [FakeToolCall(
                        name="send_file", call_id="deliver",
                        arguments='{"path": "assets/shot.png", "caption": "刚拍的"}',
                    )]),
                    (ReplyType.SIMPLE_REPLY, "图片中有一张桌子。"),
                ])
                agent = self._vision_agent(workspace, storage, model_client, [
                    create_view_image_tool(workspace_dir=str(workspace)),
                    create_send_file_tool(workspace_dir=str(workspace)),
                ])
                events = [event async for event in Agent.chat_events(
                    agent, user_message="拍张照片并描述画面", user_id="alice",
                    channel="api", stream=stream, event_id="photo-request",
                )]

                self.assertEqual(len(model_client.calls), 3)
                self.assertEqual([len(self._current_task_image_urls(call)) for call in model_client.calls], [0, 1, 1])
                self.assertTrue(any(
                    "Artifact attached" in str(message.get("content", ""))
                    for message in model_client.calls[2]
                ))
                completed = [event for event in events if event["type"] == "message_done"]
                self.assertEqual([event["content"] for event in completed], ["", "图片中有一张桌子。"])
                self.assertEqual(completed[0]["attachments"][0]["path"], "assets/shot.png")
                self.assertNotIn("attachments", completed[1])
                self.assertNotEqual(completed[0]["message_id"], completed[1]["message_id"])
                self.assertEqual([event["type"] for event in events].count("done"), 1)
                self.assertEqual(events[-1]["type"], "done")
                self.assertFalse(any(event["type"] == "error" for event in events))
                self.assertEqual(agent.memory_handler.experience_messages, storage.messages)
                self.assertEqual(storage.messages[-2].metadata["turn_id"], events[0]["turn_id"])
                self.assertEqual(storage.messages[-1].metadata["turn_id"], events[0]["turn_id"])

                replay = [event async for event in Agent.chat_events(
                    agent, user_message="拍张照片并描述画面", user_id="alice",
                    channel="api", stream=stream, event_id="photo-request",
                )]
                self.assertEqual([event for event in replay if event["type"] == "message_done"], completed)
                self.assertEqual(len(model_client.calls), 3)
                self.assertEqual(len(storage.messages), 3)

    async def test_chat_events_delivers_multiple_files_once_before_final_reply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            (workspace / "first.txt").write_text("first")
            (workspace / "second.txt").write_text("second")
            storage = InMemoryMessageStorage()
            model_client = SnapshotModelClient([
                (ReplyType.TOOL_CALL, [FakeToolCall(
                    name="send_file", call_id="first", arguments='{"path": "first.txt"}',
                )]),
                (ReplyType.TOOL_CALL, [
                    FakeToolCall(name="send_file", call_id="repeat", arguments='{"path": "first.txt"}'),
                    FakeToolCall(name="send_file", call_id="second", arguments='{"path": "second.txt"}'),
                ]),
                (ReplyType.SIMPLE_REPLY, "Both reports are attached."),
            ])
            agent = self._vision_agent(workspace, storage, model_client, [
                create_send_file_tool(workspace_dir=str(workspace)),
            ])
            events = [event async for event in Agent.chat_events(agent, user_message="Send both reports", user_id="alice")]

            displayed = [attachment["path"] for event in events for attachment in event.get("attachments", [])]
            self.assertEqual(displayed, ["first.txt", "second.txt"])
            self.assertEqual(len(model_client.calls), 3)
            self.assertEqual(storage.messages[-1].content, "Both reports are attached.")
            self.assertEqual([event["type"] for event in events].count("done"), 1)

    async def test_chat_events_preserves_delivery_when_continuation_fails_or_exhausts(self):
        for continuation in ("error", "empty", "exhausted", "cancelled"):
            with self.subTest(continuation=continuation), tempfile.TemporaryDirectory() as tmpdir:
                workspace = Path(tmpdir).resolve()
                (workspace / "report.txt").write_text("report")
                responses = [(ReplyType.TOOL_CALL, [FakeToolCall(
                    name="send_file", arguments='{"path": "report.txt"}',
                )])]
                if continuation == "error":
                    responses.append((ReplyType.ERROR, ModelErrorEvent(code="model_call_failed", message="failed")))
                elif continuation == "empty":
                    responses.append((ReplyType.SIMPLE_REPLY, ""))
                storage = InMemoryMessageStorage()
                model_client = SnapshotModelClient(responses)
                agent = self._vision_agent(workspace, storage, model_client, [
                    create_send_file_tool(workspace_dir=str(workspace)),
                ])
                events = []
                async for event in Agent.chat_events(
                    agent, user_message="Send and explain the report", user_id="alice",
                    max_agent_loops=1 if continuation == "exhausted" else 3,
                ):
                    events.append(event)
                    if continuation == "cancelled" and event["type"] == "message_done":
                        agent.abort()

                displayed = [attachment["path"] for event in events for attachment in event.get("attachments", [])]
                self.assertEqual(displayed, ["report.txt"])
                terminal = next(event for event in events if event["type"] in {"error", "aborted"})
                self.assertTrue(terminal["needs_review"])
                self.assertEqual([event["type"] for event in events].count("done"), 1)
                self.assertEqual(storage.messages[-1].metadata["attachments"][0]["path"], "report.txt")
                record = (await agent.turn_store.list_records())[0]
                self.assertEqual(record["state"], "cancelled" if continuation == "cancelled" else "failed")


class ToolExecutorTransientTests(unittest.IsolatedAsyncioTestCase):
    async def test_execute_single_does_not_persist_tool_messages(self):
        async def lookup(value: str) -> dict:
            return {"value": value}

        storage = InMemoryMessageStorage()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=storage,
            client=None,
        )

        tool_message, display_result = await executor.execute_single(
            FakeToolCall(name="lookup", arguments='{"value": "ok"}')
        )

        self.assertEqual(tool_message["role"], "tool")
        self.assertEqual(tool_message["tool_call_id"], "call-1")
        self.assertEqual(tool_message["content"], '{"value":"ok"}')
        self.assertIsNone(display_result)
        self.assertEqual(storage.messages, [])

    async def test_runtime_log_omits_tool_payloads(self):
        async def lookup(value):
            return "private-output"
        executor = ToolExecutor(tool_manager=FakeToolManager(tools={"lookup": lookup}),
                                message_storage=InMemoryMessageStorage(), client=None)
        with self.assertLogs("xagent.core.tooling.executor", level="INFO") as logs:
            message, _ = await executor.execute_single(FakeToolCall(arguments='{"value":"private-input"}'))
        self.assertEqual(message["content"], "private-output")
        self.assertNotIn("private-", str(logs.output))
        self.assertIn("output_chars=14", str(logs.output))

    async def test_execute_single_records_tool_observation(self):
        async def lookup(value: str) -> dict:
            return {"value": value}

        observability = FakeObservabilityRuntime()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=InMemoryMessageStorage(),
            client=None,
            observability=observability,
        )

        await executor.execute_single(
            FakeToolCall(name="lookup", arguments='{"value": "ok"}')
        )

        self.assertEqual(len(observability.tool_calls), 1)
        self.assertEqual(observability.tool_calls[0]["name"], "lookup")
        self.assertEqual(observability.tool_calls[0]["call_id"], "call-1")
        self.assertEqual(observability.tool_calls[0]["arguments"], {"value": "ok"})

    async def test_artifact_tool_result_exposes_structured_attachment(self):
        async def attach() -> dict:
            return {
                "status": "ok",
                "type": "artifact_attachment",
                "artifact": {
                    "kind": "file",
                    "path": "reports/out.pdf",
                    "blob_url": "/api/workspace/blob?path=reports%2Fout.pdf",
                    "mime_type": "application/pdf",
                    "file_name": "out.pdf",
                    "caption": "Report",
                },
            }

        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"send_file": attach}),
            message_storage=InMemoryMessageStorage(),
            client=None,
        )

        tool_message, display_result = await executor.execute_single(FakeToolCall(name="send_file"))

        self.assertIn("Artifact attached by tool `send_file`", tool_message["content"])
        self.assertIsNotNone(display_result)
        self.assertEqual(display_result.content, "")
        self.assertEqual(display_result.attachments[0]["kind"], "file")
        self.assertEqual(display_result.attachments[0]["caption"], "Report")

    async def test_handle_tool_calls_appends_standard_assistant_and_tool_messages(self):
        async def first() -> str:
            return "one"

        async def second() -> str:
            return "two"

        storage = InMemoryMessageStorage()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"first": first, "second": second}),
            message_storage=storage,
            client=None,
        )
        messages = [{"role": "user", "content": "run tools"}]

        result = await executor.handle_tool_calls(
            [
                FakeToolCall(name="first", call_id="call-1"),
                FakeToolCall(name="second", call_id="call-2"),
            ],
            messages,
            max_concurrent_tools=2,
        )

        self.assertIsNone(result)
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(len(messages[1]["tool_calls"]), 2)
        self.assertEqual(messages[2], {"role": "tool", "tool_call_id": "call-1", "content": "one"})
        self.assertEqual(messages[3], {"role": "tool", "tool_call_id": "call-2", "content": "two"})

    async def test_handle_tool_calls_appends_reasoning_content_when_present(self):
        async def lookup() -> str:
            return "ok"

        storage = InMemoryMessageStorage()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=storage,
            client=None,
        )
        messages = [{"role": "user", "content": "run tool"}]

        result = await executor.handle_tool_calls(
            [FakeToolCall(name="lookup", call_id="call-1")],
            messages,
            max_concurrent_tools=1,
        )

        self.assertIsNone(result)
        self.assertNotIn("reasoning_content", messages[1])

        messages = [{"role": "user", "content": "run tool"}]
        result = await executor.handle_tool_calls(
            [ChatToolCall(
                call_id="call-1",
                name="lookup",
                arguments="{}",
                reasoning_content="I need this tool result before answering.",
            )],
            messages,
            max_concurrent_tools=1,
        )

        self.assertIsNone(result)
        self.assertEqual(messages[1]["reasoning_content"], "I need this tool result before answering.")

    async def test_handle_tool_calls_appends_responses_replay_items_and_outputs(self):
        async def lookup() -> str:
            return "ok"

        response_items = [
            {"type": "reasoning", "encrypted_content": "encrypted"},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "lookup",
                "arguments": "{}",
            },
        ]
        storage = InMemoryMessageStorage()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"lookup": lookup}),
            message_storage=storage,
            client=None,
        )
        messages = [{"role": "user", "content": "run tool"}]

        result = await executor.handle_tool_calls(
            [ChatToolCall(
                call_id="call-1",
                name="lookup",
                arguments="{}",
                response_items=response_items,
            )],
            messages,
            max_concurrent_tools=1,
        )

        self.assertIsNone(result)
        self.assertEqual(messages[1], response_items[0])
        self.assertEqual(messages[2], response_items[1])
        self.assertEqual(
            messages[3],
            {"type": "function_call_output", "call_id": "call-1", "output": "ok"},
        )

    async def test_direct_image_output_uses_prompt_without_caption_call(self):
        async def draw(prompt: str) -> str:
            return "data:image/png;base64,abc"

        client = FakeOpenAIClient()
        executor = ToolExecutor(
            tool_manager=FakeToolManager(tools={"draw": draw}),
            message_storage=InMemoryMessageStorage(),
            client=client,
        )

        tool_message, display_result = await executor.execute_single(
            FakeToolCall(name="draw", arguments='{"prompt": "draw a chart"}')
        )

        self.assertEqual(
            tool_message["content"],
            "[Image returned by tool `draw` and displayed to user. Prompt: draw a chart.]",
        )
        self.assertIsNotNone(display_result)
        self.assertEqual(display_result.content, "data:image/png;base64,abc")
        self.assertEqual(display_result.description, tool_message["content"])
        self.assertEqual(client.responses_api.calls, [])
        self.assertEqual(client.chat_completions.calls, [])


if __name__ == "__main__":
    unittest.main()
