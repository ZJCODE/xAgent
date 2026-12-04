"""Reusable fakes for agent, OpenAI, and CLI launcher tests."""
from __future__ import annotations

from types import SimpleNamespace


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


def chat_response(content=None, tool_calls=None, reasoning_content=None):
    message = SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        reasoning_content=reasoning_content,
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


def anthropic_response(content):
    return SimpleNamespace(content=content, stop_reason="end_turn")


def responses_response(output_text=None, output=None):
    return SimpleNamespace(output_text=output_text, output=output or [])


class LauncherFakeUIBase:
    """Minimal ``TerminalUI`` stand-in shared by launcher CLI tests."""

    def clear(self):
        return None

    def pause(self, message="Press Enter to continue"):
        del message
        return None

    def print_panel(self, *args, **kwargs):
        raise AssertionError("No error panel expected")


class FakeCLIMinimalAgent:
    """Lightweight agent stub for interactive and single-shot CLI chat tests."""

    model = "gpt-test"
    tools = {}

    def __init__(self, *, single_reply: str = "single reply"):
        self.flush_count = 0
        self.call_kwargs = None
        self._single_reply = single_reply

    async def _client(self):
        return None

    async def flush_memory(self):
        self.flush_count += 1

    async def __call__(self, **kwargs):
        self.call_kwargs = kwargs
        return self._single_reply


class FakeCLIChatEventsAgent:
    """Yields scripted ``chat_events`` payloads for CLI output tests."""

    def __init__(self, *, content: str = "", attachments=None):
        self._content = content
        self._attachments = list(attachments or [])

    async def chat_events(self, **kwargs):
        del kwargs
        yield {"type": "message_start"}
        yield {
            "type": "message_done",
            "content": self._content,
            "attachments": self._attachments,
        }
        yield {"type": "done"}