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
