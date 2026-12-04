"""Fakes for agent chat-flow and tool-loop tests."""
from __future__ import annotations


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
                    "function": {"name": "attach_artifact", "arguments": "{}"},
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