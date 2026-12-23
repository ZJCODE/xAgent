"""Event ordering, outbound safety, and model round telemetry."""
import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace

from xagent.core.agent import Agent
from xagent.core.context.diagnostics import TurnTiming, measured, provider_request, provider_usage
from xagent.core.outbound import DirectTextPrefix, normalize_outbound_reply
from xagent.core.providers import MODEL_API_OPENAI_CHAT_COMPLETIONS


class SplitStream:
    def __init__(self, parts):
        self.chat = SimpleNamespace(completions=self)
        self.parts = parts
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append(kwargs)

        async def events():
            for part in self.parts:
                yield {"choices": [{"delta": {"content": part}}]}
            yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}

        return events()


class ReplyLatencyTests(unittest.IsolatedAsyncioTestCase):
    def build(self, provider):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        agent = Agent(workspace=tmp.name, client=provider, model_api=MODEL_API_OPENAI_CHAT_COMPLETIONS)
        self.addAsyncCleanup(agent.memory_handler.cancel_maintenance)
        self.addAsyncCleanup(agent.working_context_compactor.wait_for_refresh)
        return agent

    async def test_old_command_is_plain_text_and_replay_keeps_single_response(self):
        provider = SplitStream(["Hello", " world", "!"])
        agent = self.build(provider)
        prompt = "/direct translate"
        events = [e async for e in agent.chat_events(prompt, channel="api", stream=True, event_id="a")]
        self.assertTrue(provider.requests[0]["tools"])
        self.assertIn(prompt, str(provider.requests[0]["messages"]))
        self.assertEqual([e["type"] for e in events].count("message_start"), 1)
        self.assertEqual("".join(e["delta"] for e in events if e["type"] == "message_delta"), "Hello world!")
        replay = [e async for e in agent.chat_events(prompt, channel="api", stream=True, event_id="a")]
        self.assertEqual([e["content"] for e in replay if e["type"] == "message_done"], ["Hello world!"])
        self.assertEqual(len(provider.requests), 1)
        report = agent.context_reports[0]
        self.assertGreaterEqual(report["queue_ms"], 0)
        self.assertEqual(report["round_metrics"][0]["attempts"], 1)

    async def test_regular_group_and_scheduled_keep_tools(self):
        for kw in ({}, {"room_name": "room"}, {"inbox_kind": "scheduled_turn"}):
            provider = SplitStream(["Hi", " there"])
            agent = self.build(provider)
            events = [e async for e in agent.chat_events("translate", stream=True, channel="web", **kw)]
            self.assertEqual(events[-1]["type"], "done")
            self.assertTrue(provider.requests[0]["tools"])

    def test_any_chunk_boundary_preserves_normalized_prefix(self):
        for raw in ["  hello", "a\n\n\nb", "[speaker: Bob]\nHello", "hi! [x](y)", "a\n\nb", "你好 world"]:
            expected, _ = normalize_outbound_reply(raw)
            for i in range(1, len(raw)):
                prefix = DirectTextPrefix()
                sent = prefix.push(raw[:i]) + prefix.push(raw[i:])
                self.assertTrue(expected.startswith(sent))
                self.assertEqual(prefix.sent, len(sent))

    async def test_round_counters_reset_and_merge_retries_without_recording_text(self):
        async def events(count):
            for _ in range(count):
                provider_request()
                provider_usage(None)
                provider_usage({"output_tokens_details": {"reasoning_tokens": 4}, "output_tokens": 8})
            yield SimpleNamespace(delta="private")

        report = {}
        timing = TurnTiming(report)
        for count in (2, 1):
            usage = {}
            async for _ in measured(events(count), usage, timing):
                pass
            timing.add_usage(usage)
            timing.finish_model()
        self.assertNotIn("private", repr(report))
        for row, count in zip(report["round_metrics"], (2, 1)):
            self.assertEqual(row["attempts"], count)
            self.assertEqual(row["tokens_reasoning"], 4 * count)
            self.assertIn("first_event_ms", row)
            self.assertIn("first_text_ms", row)

    async def test_disconnect_after_first_delta_closes_stream_and_releases_turn(self):
        provider = SplitStream(["first", "more"])
        agent = self.build(provider)
        closed = asyncio.Event()

        async def model(**kwargs):
            try:
                yield SimpleNamespace(type="delta", delta="first", final_answer=True)
                await asyncio.Event().wait()
            finally:
                closed.set()

        agent.model_client.model_turn_events = model
        events = agent.chat_events("reply", stream=True, channel="cli")
        async for event in events:
            if event["type"] == "message_delta":
                break
        await events.aclose()
        self.assertTrue(closed.is_set())
        self.assertFalse(agent.inbox.busy)

    async def test_http11_consumes_eof_and_does_not_retry_stalled_tail(self):
        from tests.test_model_limits import httpx, sdk_client, success_response
        from xagent.core.handlers.model import ModelClient
        from xagent.core.providers import MODEL_API_OPENAI_RESPONSES as api

        class Tail(httpx.AsyncByteStream):
            reads = 0
            closed = False

            async def __aiter__(self):
                frame = {"type": "response.completed", "response": success_response(api).json()}
                yield f"data: {json.dumps(frame)}\n\n".encode()
                self.reads += 1
                if stall:
                    await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        for stall in (False, True):
            tail = Tail()
            async with sdk_client(api, lambda req: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=tail)) as client:
                model = ModelClient(client, "test", model_api=api)
                async with asyncio.timeout(2):
                    events = [e async for e in model.model_turn_events([], None, stream=True)]
                self.assertEqual([e.delta for e in events], ["ok"])
                self.assertEqual(tail.reads, 1)
                self.assertTrue(tail.closed)


class ResponseFrames:
    """A Responses endpoint whose terminal event can be held by the test."""
    def __init__(self, *turns):
        self.responses = self
        self.turns = iter(turns)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return next(self.turns)


async def frames(*messages, gate=None, tool=None, skills=(), finish=True):
    output = []
    for index, (phase, text) in enumerate(messages):
        item = {"type": "message", "role": "assistant", "phase": phase, "id": f"m{index}"}
        yield {"type": "response.output_item.added", "output_index": index, "item": item}
        yield {"type": "response.output_text.delta", "output_index": index, "delta": text}
        output.append({**item, "content": [{"type": "output_text", "text": text}]})
    if gate:
        await gate.wait()
    if not finish:
        return
    for name in skills:
        output.append({"type": "function_call", "call_id": f"read_{name}", "name": "read_skill",
                       "arguments": json.dumps({"skill_name": name})})
    if tool:
        output.append({"type": "function_call", "call_id": "call_1", "name": tool, "arguments": "{}"})
    yield {"type": "response.completed", "response": {"status": "completed", "output": output}}


class AutomaticReplyTests(unittest.IsolatedAsyncioTestCase):
    def build(self, *turns, skills=False):
        from pathlib import Path
        from xagent.components.skills import SkillsStorageLocal
        from xagent.tools.skills_tool import create_read_skill_tool

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = SkillsStorageLocal(Path(tmp.name) / "skills", seed_builtins=False)
        tools = []
        if skills:
            for name in ("alpha", "beta"):
                storage.create_skill(name=name, description="Local text", body=f"Body of {name}")
            tools.append(create_read_skill_tool(storage))
        self.provider = ResponseFrames(*turns)
        agent = Agent(workspace=tmp.name, client=self.provider, skills_storage=storage, tools=tools)
        self.addAsyncCleanup(agent.memory_handler.cancel_maintenance)
        self.addAsyncCleanup(agent.working_context_compactor.wait_for_refresh)
        return agent

    async def test_phase_streams_without_command_and_keeps_tools_and_steering(self):
        gate = asyncio.Event()
        agent = self.build(frames(("commentary", "internal"), ("final_answer", "first"), gate=gate),
                           frames(("final_answer", "second")))
        events = []
        async with asyncio.timeout(5):
            async for event in agent.chat_events("Please write a story", channel="api", stream=True):
                events.append(event)
                if event.get("delta") == "first":
                    self.assertTrue(await agent.steer(event["turn_id"], "Continue", channel="api",
                                                      user_id="default_user"))
                    gate.set()
        self.assertEqual([e["delta"] for e in events if e["type"] == "message_delta"], ["first", "second"])
        self.assertEqual([e["phase"] for e in events if e["type"] == "message_done"], ["interim", "final"])
        self.assertNotIn("internal", repr(events))
        for req in self.provider.requests:
            self.assertIn("read_memory", {t["name"] for t in req["tools"]})
            self.assertEqual(str(req["input"]).count("<turn_context>"), 1)

    async def test_unlabelled_text_before_silent_finish_stays_hidden(self):
        agent = self.build(frames((None, "internal"), tool="finish_without_reply"))
        events = [e async for e in agent.chat_events("check", stream=True)]
        self.assertEqual(events[-1]["output"], "silent")
        self.assertNotIn("internal", repr(events))

    async def test_scheduled_turn_cannot_publish_early(self):
        agent = self.build(frames(("final_answer", "private"), tool="finish_without_reply"))
        events = [e async for e in agent.chat_events("check", stream=True, inbox_kind="scheduled_turn")]
        self.assertEqual(events[-1]["output"], "silent")
        self.assertNotIn("private", repr(events))

    async def test_interrupted_stream_never_reveals_pending_link(self):
        agent = self.build(frames(("final_answer", "public [secret](internal"), finish=False))
        events = [e async for e in agent.chat_events("rewrite", stream=True)]
        self.assertNotIn("secret", repr(events))
        self.assertEqual(events[-2]["type"], "error")
        self.assertEqual(events[-2]["partial_content"], "public")
        self.assertNotIn("message_done", [e["type"] for e in events])
        self.assertEqual(len(self.provider.requests), 1)

    async def test_attachment_and_transcript_normalization(self):
        for parts in [["[spea", "ker: A]\n", "answer"], ["answer ", "!", "[file](sample.txt)"]]:
            agent = self.build(frames(*[("final_answer", part) for part in parts]))
            (agent.workspace_dir / "sample.txt").write_text("hello")
            events = [e async for e in agent.chat_events("text", stream=True)]
            self.assertEqual("".join(e["delta"] for e in events if e["type"] == "message_delta"), "answer")
            done, = [e for e in events if e["type"] == "message_done"]
            self.assertEqual(done["content"], "answer")
            if parts[0] == "answer ":
                self.assertEqual(len(done["attachments"]), 1)

    async def test_named_skills_are_read_only_when_requested_by_model(self):
        agent = self.build(frames(skills=("alpha", "beta")), frames(("final_answer", "ok")), skills=True)
        events = [e async for e in agent.chat_events("读取 alpha、beta 技能", channel="web", stream=True)]
        self.assertEqual([e["name"] for e in events if e["type"] == "tool_call"], ["read_skill"] * 2)
        first, second = self.provider.requests
        self.assertFalse(any(i.get("type") == "function_call" for i in first["input"]))
        self.assertIn("read_skill", {t["name"] for t in first["tools"]})
        items = second["input"]
        reads = [i for i in items if i.get("type") == "function_call"]
        results = [i for i in items if i.get("type") == "function_call_output"]
        self.assertEqual([i["call_id"] for i in reads], [i["call_id"] for i in results])
        self.assertEqual(len(results), 2)
        for name, result in zip(("alpha", "beta"), results):
            self.assertIn(f"Body of {name}", result["output"])
            self.assertNotIn('"revision"', result["output"])
        self.assertIn("<turn_context>", items[-1]["content"])
        self.assertEqual(agent.context_reports[0]["tool_calls"], 2)
        self.assertEqual(events[-1]["output"], "reply")

    async def test_skill_reads_honor_guards_and_disabled_skills(self):
        from xagent.core.tooling.guards import ToolGuardResult
        from unittest.mock import AsyncMock

        agent = self.build(*(frames(("final_answer", "ok")) for _ in range(4)),
                           frames(skills=("alpha",)), frames(("final_answer", "denied")), skills=True)
        agent.skills_storage.set_enabled("beta", False)
        deny = AsyncMock(return_value=ToolGuardResult.deny("denied"))
        agent.tool_executor.guards.append(SimpleNamespace(pre_execute=deny))
        for text in ("不要读取 alpha 技能", "读取 beta 技能", "读取 alpha 技能", "Use alpha skill"):
            events = [e async for e in agent.chat_events(text, stream=True)]
            self.assertEqual(events[-1]["output"], "reply")
            self.assertFalse(any(e["type"] == "tool_call" for e in events))
        deny.assert_not_awaited()
        events = [e async for e in agent.chat_events("Check the skill", stream=True)]
        self.assertEqual(events[-1]["output"], "reply")
        deny.assert_awaited_once()
        self.assertNotIn("Body of alpha", repr(self.provider.requests))
        self.assertNotIn("Body of beta", repr(self.provider.requests))

    async def test_clock_follows_complete_tool_pairs_and_preserves_prefix(self):
        from xagent.utils.tool_decorator import function_tool

        @function_tool(name="lookup", description="Read a local value", retry_safety="read_only")
        async def lookup():
            return "value"

        agent = self.build(frames(("commentary", "hidden"), tool="lookup"),
                           frames(("final_answer", "visible")),
                           frames(("final_answer", "next")))
        agent.tool_manager.register_tools([lookup])
        events = [e async for e in agent.chat_events("Check", channel="api", stream=True)]
        self.assertNotIn("hidden", repr(events))
        self.assertEqual([e["delta"] for e in events if e["type"] == "message_delta"], ["visible"])
        first, second = [r["input"] for r in self.provider.requests]
        self.assertEqual(first[:-1], second[:len(first) - 1])
        self.assertEqual(second[-2]["type"], "function_call_output")
        self.assertEqual(second[-2]["call_id"], second[-3]["call_id"])
        self.assertEqual(second[-4]["phase"], "commentary")
        self.assertIn("<turn_context>", second[-1]["content"])
        self.assertEqual(str(second).count("<turn_context>"), 1)
        self.assertIn("<iteration>1</iteration>", first[-1]["content"])
        self.assertIn("<iteration>2</iteration>", second[-1]["content"])

        events = [e async for e in agent.chat_events("Next", channel="api", stream=True)]
        self.assertEqual(events[-1]["output"], "reply")
        self.assertEqual(len(self.provider.requests), 3)
        self.assertIn("<iteration>1</iteration>", self.provider.requests[-1]["input"][-1]["content"])

    async def test_malformed_call_after_public_final_never_executes(self):
        from xagent.utils.tool_decorator import function_tool

        calls = []

        @function_tool(name="update", description="Modify a local value")
        async def update():
            calls.append("unexpected")

        agent = self.build(frames(("final_answer", "Answer"), tool="update"))
        agent.tool_manager.register_tools([update])
        events = [e async for e in agent.chat_events("Question", stream=True)]
        self.assertEqual(events[-2]["type"], "error")
        self.assertNotIn("message_done", [e["type"] for e in events])
        self.assertFalse(calls)
