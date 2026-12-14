import asyncio
import unittest

from xagent.core.context.diagnostics import measured, provider_usage
from xagent.core.handlers.model import ModelClient


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_interleaved_provider_counts(self):
        async def events(amount):
            provider_usage({"input_tokens": amount, "cache_read_input_tokens": 10})
            yield "a"
            await asyncio.sleep(0)
            provider_usage({"output_tokens": 8, "private": "secret"})
            yield "b"

        async def read(amount):
            report = {}
            async for _ in measured(events(amount), report):
                provider_usage({"input_tokens": 9999})
            self.assertEqual(report, {"provider_input": amount + 10, "provider_output": 8})

        await asyncio.gather(read(10), read(20))

    async def test_chat_final_usage_chunk(self):
        async def stream():
            yield {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}]}
            yield {"choices": [], "usage": {"prompt_tokens": 47, "completion_tokens": 1}}
        report = {}
        client = ModelClient(client=object(), model="test")
        async for _ in measured(client._iter_chat_turn_events(stream()), report):
            pass
        self.assertEqual(report, {"provider_input": 47, "provider_output": 1})

    def test_response_replay_counts_output_only_and_keeps_first_text(self):
        from unittest.mock import patch
        from xagent.core.context.diagnostics import TurnTiming
        from xagent.core.handlers.model import ChatToolCall

        report = {}
        with patch("xagent.core.context.diagnostics.perf_counter", side_effect=[0, .25, .8]):
            timing = TurnTiming(report)
            timing.first_text()
            timing.first_text()
        calls = [ChatToolCall(str(i), name, args) for i, (name, args) in enumerate([
            ("lookup", "{}"), ("other", "{}"), ("lookup", '{"cursor":1}'), ("other", "invalid"),
        ])]
        timing.tools(calls, [{"type": "function_call", "arguments": "{}"},
                             {"type": "function_call_output", "output": "返回"}])
        self.assertEqual(report["tool_chars"], 2)
        self.assertEqual(report["repeat_calls"], 0)
        self.assertEqual(report["first_text_ms"], 250)

    def test_turn_timing_accumulates_provider_tokens(self):
        from xagent.core.context.diagnostics import TurnTiming

        report = {}
        timing = TurnTiming(report)
        timing.add_usage({"provider_input": 1200, "provider_output": 80})
        timing.add_usage({"provider_input": 300})
        timing.add_usage({})
        timing.add_usage(None)
        self.assertEqual(report["tokens_in"], 1500)
        self.assertEqual(report["tokens_out"], 80)
