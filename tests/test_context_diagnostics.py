import asyncio
import unittest
from types import SimpleNamespace

from xagent.core.context.diagnostics import TurnTiming, measured, provider_request, provider_usage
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
            self.assertEqual(report, {"provider_input": amount + 10, "provider_output": 8, "provider_cached": 10})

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

        report = {}
        timing = TurnTiming(report)
        timing.add_usage({"provider_input": 1200, "provider_output": 80})
        timing.add_usage({"provider_input": 300})
        timing.add_usage({})
        timing.add_usage(None)
        self.assertEqual(report["tokens_in"], 1500)
        self.assertEqual(report["tokens_out"], 80)

        self.assertIsNone(report["tokens_cached"])
        self.assertEqual(report["tokens_partial"], ["tokens_in", "tokens_out"])

    async def test_stream_snapshots_and_tool_rounds(self):
        async def events(*updates):
            provider_request()
            for update in updates:
                provider_usage(update)
                yield "delta"

        report = {}
        timing = TurnTiming(report)
        rounds = [
            [{"input_tokens": 20, "cache_read_input_tokens": 10,
              "cache_creation_input_tokens": 4, "output_tokens": 1},
             {"input_tokens": 20, "output_tokens": 6}, {"output_tokens": 6}],
            [SimpleNamespace(prompt_tokens=50, completion_tokens=0,
                             prompt_tokens_details=SimpleNamespace(cached_tokens=40))],
            [{"input_tokens": 60, "input_tokens_details": {"cached_tokens": 30},
              "output_tokens": 2}],
            [{"prompt_tokens": 30, "prompt_cache_hit_tokens": 12, "completion_tokens": 3}],
        ]
        for i, updates in enumerate(rounds):
            target = report if i == 0 else {}
            async for _ in measured(events(*updates), target, timing):
                pass
            timing.add_usage(target)
            timing.finish_model()
        self.assertEqual(report["provider_input"], 34)
        self.assertEqual(report["provider_output"], 6)
        self.assertEqual(report["tokens_in"], 174)
        self.assertEqual(report["tokens_out"], 11)
        self.assertEqual(report["tokens_cached"], 92)
        self.assertEqual(report["tokens_partial"], [])

    async def test_missing_usage_on_retry_and_explicit_zero(self):
        async def events():
            provider_request()
            provider_usage({"input_tokens": 10, "output_tokens": -1, "cache_read_input_tokens": False})
            provider_request()
            provider_usage({"output_tokens": 0, "prompt_cache_hit_tokens": 0})
            yield "done"

        report = {}
        timing = TurnTiming(report)
        async for _ in measured(events(), report, timing):
            pass
        timing.add_usage(report)
        self.assertNotIn("provider_input", report)
        self.assertEqual(report["tokens_in"], 10)
        self.assertEqual(report["tokens_out"], 0)
        self.assertEqual(report["tokens_cached"], 0)
        self.assertEqual(report["tokens_partial"], ["tokens_in", "tokens_out", "tokens_cached"])
