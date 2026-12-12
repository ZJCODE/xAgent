import unittest

from xagent.core.context.budget import Budget, ContextOverflow, estimate, fit


class BudgetTests(unittest.TestCase):
    def test_reserved_output(self):
        self.assertEqual(Budget(100, 100, 5).available("test", 20), 73)
        self.assertEqual(estimate({"type": "image_url", "url": "x" * 500000}), 1536)

    def test_drop_complete_layers_and_history(self):
        def render(history, **parts):
            return history + list(parts.values())

        result, stats = fit(render, ["x" * 100, "now"], {"memory_context": "y" * 100}, "now", 12)
        self.assertEqual(result, ["now", ""])
        self.assertEqual(stats["dropped"], ["memory_context", "history"])
        with self.assertRaises(ContextOverflow):
            fit(render, ["now"], {}, "now", 1)


import tempfile
from pathlib import Path
from xagent.components.message.sqlite_messages import MessageStorage
from xagent.core.context.models import ContextRequest
from xagent.core.context.retrieval import recall
from xagent.core.handlers.message import MessageHandler


class RecallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = MessageStorage(str(Path(tmp.name) / 'messages.db'))
        self.handler = MessageHandler(self.storage)

    async def say(self, text, who="a", channel="web", **kwargs):
        return await self.handler.store_user_message(text, who, channel=channel, **kwargs)

    async def test_boundaries(self):
        old = await self.say("我正在创业 <secret>")
        await self.say("创业 wrong-user", "b")
        await self.say("创业 wrong-channel", channel="voice")
        await self.say("创业 wrong-room", room_name="r")
        await self.say("创业 wrong-policy", metadata={"memory_policy":"never"})
        current = await self.say("终于拿到投资了")
        req = ContextRequest(self.handler, current, "a")
        text, _ = await recall(req, [current])
        self.assertIn("创业 &lt;secret&gt;", text)
        self.assertNotIn("wrong", text)
        self.assertFalse((await recall(req, [old, current]))[0])
        current.room_name = "r"
        self.assertFalse((await recall(req, []))[0])

    async def test_newest_duplicate_and_long_excerpt(self):
        await self.say("robotics funding")
        await self.say("robotics funding")
        await self.say("x" * 900 + " robotics financing")
        current = await self.say("robotics")
        result, stats = await recall(ContextRequest(self.handler, current, "a"), [current])
        self.assertEqual(stats["selected"], 2)
        self.assertNotIn("messages:1 ", result)
        self.assertIn("robotics financing", result)

    async def test_deep_fts_and_clear(self):
        await self.say("机器人创业")
        for i in range(135):
            await self.say(f"unrelated {i}")
        current = await self.say("创业")
        request = ContextRequest(self.handler, current, "a")
        self.assertIn("机器人", (await recall(request, [current]))[0])
        await self.storage.clear_messages()
        self.assertFalse((await recall(request, []))[0])
