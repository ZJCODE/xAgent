"""Measure Agent.chat_events with real local stores and an offline streaming provider.

Run from the checkout with python -m scripts.benchmark_chat. Each sample uses a
fresh workspace, one optional warm-up turn and one timed turn. The provider returns a fixed
reply after the configured delay per request, optionally asking to read a skill.
"""

import argparse
import asyncio
import json
import logging
import math
import statistics
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from xagent.components.skills import SkillsStorageLocal
from xagent.core.agent import Agent
from xagent.core.providers import MODEL_API_OPENAI_CHAT_COMPLETIONS
from xagent.tools.skills_tool import create_read_skill_tool


class OfflineCompletions:
    def __init__(self, delay, read_skill):
        self.chat = SimpleNamespace(completions=self)
        self.delay = delay
        self.read_skill = read_skill
        self.requests = 0

    async def create(self, *, messages, stream, **kwargs):
        assert stream, "unexpected background model request"
        self.requests += 1
        if self.read_skill and messages[-1]["role"] != "tool":
            delta = {"tool_calls": [{"index": 0, "id": "read-1", "type": "function",
                     "function": {"name": "read_skill", "arguments": '{"skill_name":"skill-000"}'}}]}
        else:
            if self.read_skill:
                result = json.loads(messages[-1]["content"])
                assert result["skill"]["name"] == "skill-000" and "# Instructions" in result["content"]
            delta = {"content": "Ready."}

        async def chunks():
            if self.delay:
                await asyncio.sleep(self.delay)
            yield {"choices": [{"delta": delta, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]}

        return chunks()


async def sample(count, read_skill, delay, *, cold):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        skills = SkillsStorageLocal(root / "skills", seed_builtins=False)
        for index in range(count):
            name = f"skill-{index:03}"
            directory = skills.root / name
            directory.mkdir()
            (directory / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Example skill number {index}\n---\n# Instructions\n",
                encoding="utf-8",
            )
        provider = OfflineCompletions(delay, read_skill)
        agent = Agent(workspace=tmp, client=provider, skills_storage=skills,
                      tools=[create_read_skill_tool(skills)], model_api=MODEL_API_OPENAI_CHAT_COMPLETIONS)
        turns = 1 if cold else 2
        for _ in range(turns):
            first = done = None
            start = time.perf_counter()
            async for event in agent.chat_events("Hello", channel="web", stream=True):
                elapsed = (time.perf_counter() - start) * 1000
                if event["type"] == "error":
                    raise RuntimeError(event)
                if event["type"] == "message_delta" and first is None:
                    assert event["delta"] == "Ready."
                    first = elapsed
                if event["type"] == "done":
                    done = elapsed
            assert first is not None and done is not None
            await agent.working_context_compactor.wait_for_refresh()
            await agent.memory_handler.cancel_maintenance()
        assert provider.requests == turns * (2 if read_skill else 1)
        return first, done


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills", type=int, nargs="+", default=[1, 32, 128])
    parser.add_argument("--cold", action="store_true", help="Measure the first turn of a new agent")
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--model-delay-ms", type=float, default=0)
    args = parser.parse_args()
    if min(args.skills) < 1 or args.samples < 1 or args.model_delay_ms < 0:
        parser.error("skills and samples must be positive, and delay must be nonnegative")
    for count in args.skills:
        for read_skill in (False, True):
            observations = [
                await sample(count, read_skill, args.model_delay_ms / 1000, cold=args.cold)
                for _ in range(args.samples)
            ]
            row = dict(skills=count, read_skill=read_skill, cold=args.cold, model_delay_ms=args.model_delay_ms, samples=args.samples)
            for name, values in zip(("first_text", "done"), zip(*observations)):
                row[name + "_median_ms"] = round(statistics.median(values), 3)
                row[name + "_p95_ms"] = round(sorted(values)[math.ceil(len(values) * .95) - 1], 3)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    asyncio.run(main())
