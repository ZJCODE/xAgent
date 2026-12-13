"""Time real provider requests and local tools on isolated, synthetic Agent turns.

Run with python -m scripts.benchmark_live_chat --samples 5. Use the same --start
in both checkouts for paired tasks. Each JSON line is one observation, including
failures. start_ms is relative to turn entry. Per-request durations include
stream consumption, and round durations include HTTP retries inside the model
client. done_ms measures the Agent's done event, including on failed turns.
init_ms measures client and Agent construction before turn entry. connected_ms
is measured from request dispatch through TLS setup when a new connection opens.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import re
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
import yaml
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from xagent.components.memory import Note
from xagent.components.skills import SkillsStorageLocal
from xagent.core.agent import Agent
from xagent.core.config import BaseAgentConfig
from xagent.core.providers import (
    model_api_uses_anthropic_client, model_endpoint_uses_http2, normalize_reasoning_config,
    provider_base_url, provider_model_api, resolved_provider_name,
)
from xagent.core.handlers.model import ChatToolCall
from xagent.interfaces.cli.agents import resolve_agent_runtime_dir
from xagent.tools.skills_tool import create_read_skill_tool


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 2)


class TimedBody(httpx.AsyncByteStream):
    def __init__(self, body, request_start, row):
        self.body = body
        self.start = request_start
        self.row = row

    async def __aiter__(self):
        async for chunk in self.body:
            yield chunk

    async def aclose(self):
        try:
            await self.body.aclose()
        finally:
            self.row.setdefault("duration_ms", elapsed(self.start))


async def measure(provider, case, sample):
    model_api = provider_model_api(provider)
    name = resolved_provider_name(provider)
    requests, rounds, tools = [], [], []

    async def on_request(request):
        start = time.perf_counter()
        row = {"start_ms": elapsed(turn_start)}
        requests.append(row)
        request.extensions["benchmark"] = start, row

        async def trace(event, info):
            if event == "connection.connect_tcp.started":
                row["new_connection"] = True
            elif event == "connection.start_tls.complete":
                row["connected_ms"] = elapsed(start)
            # An SDK can close an SSE stream normally after the final event.
            if event.endswith(".failed") and not isinstance(info.get("exception"), GeneratorExit):
                row.setdefault("error", type(info.get("exception")).__name__)
                row.setdefault("duration_ms", elapsed(start))

        request.extensions["trace"] = trace

    async def on_response(response):
        started, row = response.request.extensions["benchmark"]
        row.update(headers_ms=elapsed(started), status=response.status_code, protocol=response.http_version)
        response.stream = TimedBody(response.stream, started, row)

    token = hashlib.sha256(f"xagent-fixture-{sample}".encode()).hexdigest()[:8].upper()
    minutes = 41 + sample
    client_type = AsyncAnthropic if model_api_uses_anthropic_client(model_api) else AsyncOpenAI
    with tempfile.TemporaryDirectory(prefix="xagent-live-latency-") as tmp:
        storage = SkillsStorageLocal(Path(tmp) / "skills", seed_builtins=False)
        storage.create_skill(
            name="handoff-check", description="核对交接事项时使用。按正文取回当前交接回执。",
            body="查询笔记标题「青榆回执」。从正文末段取得验收口令和有效分钟数，不要猜测。",
        )
        url = provider.get("base_url") or provider_base_url(name, model_api)
        init_start = time.perf_counter()
        async with httpx.AsyncClient(
            http2=client_type is AsyncOpenAI and model_endpoint_uses_http2(url),
            event_hooks={"request": [on_request], "response": [on_response]},
        ) as http:
            async with client_type(
                api_key=provider["api_key"], base_url=url,
                http_client=http,
            ) as client:
                agent = Agent(
                    workspace=tmp, client=client, model=provider["model"], model_api=model_api,
                    provider_name=name, reasoning=normalize_reasoning_config(provider),
                    model_max_tokens=provider.get("max_tokens"), skills_storage=storage,
                    tools=[create_read_skill_tool(storage)], system_prompt="你是一名细心的中文助手。",
                )
                init_ms = elapsed(init_start)
                day = date.today() - timedelta(days=2)
                if case == "diary":
                    await agent.markdown_memory.append_daily(
                        f"今天完成了青榆交接演练，验收编号 {token}，用时 {minutes} 分钟。", day)
                await agent.note_store.write(Note(
                    source={"diary": ["2025-01-01"]} if case == "tools" else {},
                    id="202501010101", title="青榆回执", keys=("青榆",),
                    body=("办理前请核实完整记录。摘要只用于定位，最终交接数据以末段为准。" * 14
                          + f"\n\n验收口令：{token}。有效时长：{minutes}分钟。"),
                ))
                await agent.note_store.write(Note(id="202501010102", title="差旅安排", body="出发前打印行程。"))
                execute = agent.tool_executor.execute_single

                async def timed_tool(raw):
                    start = time.perf_counter()
                    call = ChatToolCall.for_execution(raw)
                    row = {"name": call.name, "start_ms": elapsed(turn_start)}
                    tools.append(row)
                    try:
                        message, display = await execute(raw)
                    finally:
                        row["duration_ms"] = elapsed(start)
                    if call.name in {"read_skill", "read_memory", "search_memory"}:
                        try:
                            row["arguments"] = json.loads(call.arguments)
                            result = json.loads(message["content"])
                        except (ValueError, TypeError):
                            row["result_type"] = "non_json"
                        else:
                            if isinstance(result, dict):
                                row["status"] = result.get("status")
                                if call.name == "read_memory":
                                    body = (result.get("note") or {}).get("body", "")
                                    row["contains_expected_facts"] = token in body and f"{minutes}分钟" in body
                                elif call.name == "search_memory":
                                    row["match_count"] = len(result.get("results", []))
                    return message, display

                agent.tool_executor.execute_single = timed_tool
                model_events = agent.model_client.model_turn_events

                async def timed_round(**kwargs):
                    start = time.perf_counter()
                    row = {"start_ms": elapsed(turn_start)}
                    rounds.append(row)
                    try:
                        async for event in model_events(**kwargs):
                            if event.type in {"delta", "text"} and event.delta:
                                row.setdefault("first_text_ms", elapsed(start))
                            if event.type == "error":
                                row["duration_ms"] = elapsed(start)
                            yield event
                    finally:
                        row.setdefault("duration_ms", elapsed(start))

                agent.model_client.model_turn_events = timed_round
                prompt = (
                    "请用一句中文提醒同事：原定周三的演示改到周五下午三点。只给我可以直接发送的消息。"
                    if case == "plain" else
                    "前天发生了什么？" if case == "diary" else
                    "请按 handoff-check 技能帮我核对本次交接。只回复验收口令和有效分钟数。"
                )
                first_by_id = {}
                first = final_first = done = answer = error = None
                turn_start = time.perf_counter()
                try:
                    async for event in agent.chat_events(prompt, stream=True, channel="web"):
                        ms = elapsed(turn_start)
                        if event["type"] == "message_delta" and event.get("delta"):
                            first_by_id.setdefault(event.get("message_id"), ms)
                            if first is None:
                                first = ms
                        elif event["type"] == "message_done" and event.get("phase") == "final":
                            final_first = first_by_id.get(event.get("message_id"), ms)
                            answer = event.get("content", "")
                        elif event["type"] == "error":
                            error = event.get("error_code") or "agent_error"
                        elif event["type"] == "done":
                            done = ms
                finally:
                    await agent.working_context_compactor.wait_for_refresh()
                    await agent.memory_handler.cancel_maintenance()
    if case == "plain":
        checks = [re.search(p, answer or "") for p in (r"(周|星期|礼拜)三", r"(周|星期|礼拜)五",
                                                       r"(下午\s*[3三]|15[:：]00)", "演示")]
        checks.append(not tools)
    elif case == "diary":
        checks = ["交接" in (answer or ""), len(tools) == 1 and tools[0]["name"] == "read_memory"
                  and tools[0].get("arguments", {}).get("ref") == f"diary:{day}"]
    else:
        reply = (answer or "").upper()
        checks = [
            token in reply,
            re.search(rf"(?<!\d){minutes}(?!\d)", reply.replace(token, "")),
            any(t["name"] == "read_skill" for t in tools),
        ]
    return dict(case=case, sample=sample, model=provider["model"], init_ms=init_ms, rounds=rounds, requests=requests, tools=tools,
                first_text_ms=first, final_first_text_ms=final_first, done_ms=done, answer=answer,
                error=error, passed=all(checks) and not error and done is not None)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--case", choices=["plain", "tools", "diary", "both"], default="both")
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--start", type=int, default=1)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    config = args.config or resolve_agent_runtime_dir() / BaseAgentConfig.CONFIG_FILENAME
    provider = yaml.safe_load(config.read_text())["provider"]
    passed = True
    for sample in range(args.start, args.start + args.samples):
        for case in (["plain", "tools"] if args.case == "both" else [args.case]):
            row = await measure(provider, case, sample)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            passed = passed and row["passed"]
    return 0 if passed else 1


if __name__ == "__main__":
    # SDK exception strings can contain request details. Emit only the safe result fields above.
    logging.disable(logging.CRITICAL)
    raise SystemExit(asyncio.run(main()))
