"""Provider wire contracts, including the actual request after executing tools."""
import json
import unittest
from unittest.mock import AsyncMock

from tests import test_agent_chat_flow as chat
from tests.test_model_limits import httpx, sdk_client, success_response
from xagent.core.config import ReplyType
from xagent.core.handlers.model import ModelClient
from xagent.core.providers import (
    MODEL_API_ANTHROPIC_MESSAGES as ANTHROPIC,
    MODEL_API_OPENAI_CHAT_COMPLETIONS as CHAT,
    MODEL_API_OPENAI_RESPONSES as RESPONSES,
    PROVIDER_DEEPSEEK,
)
from xagent.core.tooling.executor import ToolExecutor
from xagent.integrations.api.chat_service import PublicHTTPException, collect_chat_response
from xagent.tools.memory_tool import create_search_memory_tool
from xagent.tools.shell_tool import run_command


LOOKUP = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}


def sse(api, events):
    frames = []
    for event in events:
        prefix = f"event: {event['type']}\n" if api == ANTHROPIC else ""
        frames.append(f"{prefix}data: {json.dumps(event)}\n\n")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="".join(frames))


def choice(delta, finish=None, index=0):
    return {"object": "chat.completion.chunk", "id": "chat", "model": "test", "created": 0,
            "choices": [{"index": index, "delta": delta, "finish_reason": finish}]}


def block_events(index, block, *deltas):
    return [
        {"type": "content_block_start", "index": index, "content_block": block},
        *({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas),
        {"type": "content_block_stop", "index": index},
    ]


def message_end(reason):
    return [{"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 10}},
            {"type": "message_stop"}]


def result_item(call_id="a", arguments="{}", name="lookup"):
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": name,
            "arguments": arguments, "status": "completed"}


def stream_text(api, text, *, truncated=False, eof=False):
    if api == CHAT:
        events = [choice({"content": text})]
        end = [choice({}, "length" if truncated else "stop"), {"choices": [], "usage": {"total_tokens": 5}}]
    elif api == ANTHROPIC:
        events = block_events(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": text})
        end = message_end("max_tokens" if truncated else "end_turn")
    else:
        events = [{"type": "response.output_text.delta", "delta": text}]
        payload = success_response(api, text).json()
        payload["status"] = "incomplete" if truncated else "completed"
        if truncated:
            payload["incomplete_details"] = {"reason": "max_output_tokens"}
        end = [{"type": f"response.{payload['status']}", "response": payload}]
    return sse(api, events if eof else events + end)


def incomplete(api, text):
    payload = success_response(api, text).json()
    if api == CHAT:
        payload["choices"][0]["finish_reason"] = "length"
    elif api == ANTHROPIC:
        payload["stop_reason"] = "max_tokens"
    else:
        payload.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
    return httpx.Response(200, json=payload)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_anthropic_turn_clock_tail_stays_in_user_messages(self):
        params = ModelClient(None, "claude-test", model_api=ANTHROPIC)._build_anthropic_create_params(
            [
                {"role": "user", "content": "task"},
                {"role": "user", "content": "<turn_context>clock</turn_context>"},
            ],
            None,
            None,
            False,
        )
        self.assertNotIn("<turn_context>", params.get("system", ""))
        self.assertEqual(len(params["messages"]), 1)
        self.assertIn("task", params["messages"][0]["content"])
        self.assertIn("<turn_context>clock</turn_context>", params["messages"][0]["content"])

    def test_resume_thinking_preserves_history_and_fills_only_missing_field(self):
        model = ModelClient(None, "deepseek-flash", provider_name="deepseek")
        fast = {"role": "assistant", "tool_calls": [{"id": "a"}]}
        prior = dict(fast, reasoning_content="prior")
        messages = model._build_create_params([prior, fast], None, None, False)["messages"]
        self.assertEqual([m["reasoning_content"] for m in messages], ["prior", ""])
        self.assertNotIn("reasoning_content", fast)

    async def events(self, api, response, *, stream=True, expected_requests=1):
        requests = []

        def handle(request):
            requests.append(request)
            return response

        async with sdk_client(api, handle) as client:
            model = ModelClient(client, "test", api)
            events = [e async for e in model.model_turn_events([], [LOOKUP], stream=stream)]
        self.assertEqual(len(requests), expected_requests)
        return events

    async def test_partial_text_and_eof_never_complete_on_any_protocol(self):
        for api in (CHAT, RESPONSES, ANTHROPIC):
            for mode in ("nonstream", "truncated", "eof"):
                with self.subTest(api=api, mode=mode):
                    stream = mode != "nonstream"
                    wire = (stream_text(api, "half", truncated=True, eof=mode == "eof")
                            if stream else incomplete(api, "half"))
                    events = await self.events(api, wire, stream=stream)
                    self.assertEqual([e.type for e in events], ["delta" if stream else "text", "error"])
                    self.assertEqual(events[0].delta, "half")
                    self.assertEqual(events[-1].error.code, "model_incomplete")
                    expected = {CHAT: "length", RESPONSES: "max_output_tokens", ANTHROPIC: "max_tokens"}
                    self.assertEqual(events[-1].error.details, "missing_terminal" if mode == "eof" else expected[api])

    async def test_partial_receipt_precedes_http_error_and_replays_without_calling_model(self):
        for api in (CHAT, RESPONSES, ANTHROPIC):
            with self.subTest(api=api):
                requests = []

                def handle(request):
                    requests.append(request)
                    return incomplete(api, "unfinished")

                async with sdk_client(api, handle) as client:
                    storage = chat.InMemoryMessageStorage()
                    agent = chat.AgentChatFlowTests()._build_agent(storage, ModelClient(client, "test", api))
                    args = dict(user_message="hello", user_id="alice", event_id="same-event", stream=False)
                    with self.assertRaises(PublicHTTPException) as caught:
                        await collect_chat_response(agent.chat_events(**args))
                    error = caught.exception.payload
                    self.assertEqual(error["partial_content"], "unfinished")
                    self.assertEqual(error["error_code"], "model_incomplete")
                    self.assertEqual([m.content for m in storage.messages], ["hello"])
                    self.assertEqual((await agent.turn_store.list_records())[0]["state"], "failed")
                    replay = [e async for e in agent.chat_events(**args)]
                    self.assertEqual([e["type"] for e in replay], ["error", "done"])
                    self.assertEqual(replay[0], error)
                    self.assertEqual(len(requests), 1)

    async def test_command_repair_preserves_results_and_blocks_replay(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                requests = []
                arguments = [
                    '{"command":"first"}',
                    '{"command":"SECRET',
                    '{"timeout":30, "command":"first","working_directory":"."}',
                    '{"command":"second"}',
                ]

                def handle(request):
                    requests.append(json.loads(request.content))
                    n = len(requests)
                    if n > len(arguments):
                        return stream_text(CHAT, "done") if stream else success_response(CHAT, "done")
                    call = {"type": "function", "id": f"call-{n}", "function": {
                        "name": "run_command", "arguments": arguments[n - 1]}}
                    if stream:
                        return sse(CHAT, [choice({"content": "working"}),
                            choice({"tool_calls": [{"index": 0, **call}]}, "tool_calls")])
                    payload = success_response(CHAT, "working").json()
                    payload["choices"][0]["finish_reason"] = "tool_calls"
                    payload["choices"][0]["message"]["tool_calls"] = [call]
                    return httpx.Response(200, json=payload)

                async with sdk_client(CHAT, handle) as client:
                    model = ModelClient(client, "deepseek-flash", CHAT, provider_name=PROVIDER_DEEPSEEK)
                    storage = chat.InMemoryMessageStorage()
                    run = AsyncMock(return_value="completed")
                    run.retry_safety = "external"
                    agent = chat.AgentChatFlowTests()._build_agent(storage, model, tools={"run_command": run})
                    agent.workspace_dir = "/tmp"
                    agent.tool_manager.cached_tool_specs = [
                        {"type": "function", "function": {"name": "run_command", "parameters": {"type": "object"}}}]
                    agent.tool_executor = ToolExecutor(agent.tool_manager, storage, client)
                    with self.assertLogs("xagent.core.handlers.model", level="WARNING") as logs:
                        events = [e async for e in agent.chat_events(user_message="run", user_id="alice", stream=stream)]
                self.assertEqual([c.kwargs["command"] for c in run.await_args_list], ["first", "second"])
                self.assertEqual(len(requests), 5)
                self.assertEqual([e["content"] for e in events if e["type"] == "message_done" and e.get("phase") == "final"], ["done"])
                self.assertIn("malformed_json", str(requests[2]))
                self.assertIn("duplicate_action", str(requests[3]))
                self.assertIn("completed", str(requests[3]))
                self.assertNotIn("Tool correction", str(requests[4]))
                self.assertNotIn("SECRET", str(requests) + str(logs.output))
                self.assertIn("json_position=11", str(logs.output))
                self.assertIn("json_issue=unterminated_string", str(logs.output))
                self.assertIn("tool=run_command", str(logs.output))
                self.assertFalse(any(e.get("delta") == "working" or e.get("content") == "working" for e in events))
                self.assertEqual([m.content for m in storage.messages], ["run", "done"])

    async def test_memory_repair_can_switch_tools_and_expand_batch(self):
        specs = [create_search_memory_tool(None).tool_spec, run_command.tool_spec]
        for stream in (False, True):
            with self.subTest(stream=stream):
                requests = []

                def handle(request):
                    requests.append(json.loads(request.content))
                    batch = [("search_memory", '{"query": SECRET}')] if len(requests) == 1 else [
                        ("search_memory", '{"query": ["甲"]}'),
                        ("search_memory", '{"query": ["乙"]}'),
                        ("run_command", '{"command":"pwd"}'),
                    ]
                    calls = [{"type": "function", "id": f"call-{i}",
                              "function": {"name": name, "arguments": args[:10] if stream else args}}
                             for i, (name, args) in enumerate(batch)]
                    if stream:
                        # Split and interleave argument fragments at the reported offset.
                        heads = [{"index": i, **call} for i, call in enumerate(calls)]
                        tails = [{"index": i, "function": {"arguments": args[10:]}}
                                 for i, (_, args) in enumerate(batch)]
                        return sse(CHAT, [choice({"tool_calls": heads}),
                                          choice({"tool_calls": tails[::-1]}, "tool_calls")])
                    payload = success_response(CHAT, "").json()
                    payload["choices"][0]["finish_reason"] = "tool_calls"
                    payload["choices"][0]["message"]["tool_calls"] = calls
                    return httpx.Response(200, json=payload)

                async with sdk_client(CHAT, handle) as client:
                    model = ModelClient(client, "deepseek-flash", CHAT, provider_name=PROVIDER_DEEPSEEK)
                    with self.assertLogs("xagent.core.handlers.model", level="WARNING") as logs:
                        events = [e async for e in model.model_turn_events([], specs, stream=stream)]
                self.assertEqual(len(requests), 2)
                self.assertEqual([e.type for e in events], ["tool_calls"])
                self.assertEqual([c.name for c in events[0].tool_calls],
                                 ["search_memory", "search_memory", "run_command"])
                self.assertEqual([json.loads(c.arguments) for c in events[0].tool_calls],
                                 [{"query": ["甲"]}, {"query": ["乙"]}, {"command": "pwd"}])
                self.assertIn("You may call any tool", str(requests[1]))
                self.assertIn("json_position=10", str(logs.output))
                self.assertIn("json_issue=bare_word", str(logs.output))
                self.assertNotIn("SECRET", str(requests) + str(logs.output))

    async def test_repair_blocks_duplicate_actions_in_new_tool_batch(self):
        requests = []

        def handle(request):
            requests.append(request)
            items = ([result_item("bad", '{"query": “SECRET”}', "search_memory")] if len(requests) == 1 else
                     [result_item("a", '{"command":"pwd"}', "run_command"),
                      result_item("b", '{"command":" pwd ", "timeout":5}', "run_command")])
            return sse(RESPONSES, [{"type": "response.completed", "response": {
                "status": "completed", "output": items}}])

        async with sdk_client(RESPONSES, handle) as client:
            model = ModelClient(client, "test", RESPONSES)
            specs = [create_search_memory_tool(None).tool_spec, run_command.tool_spec]
            with self.assertLogs("xagent.core.handlers.model", level="WARNING") as logs:
                events = [e async for e in model.model_turn_events([], specs, stream=True)]
        self.assertEqual(len(requests), 3)
        self.assertEqual([e.type for e in events], ["error"])
        self.assertEqual(events[0].error.code, "tool_replay_blocked")
        self.assertIn("json_issue=non_json_quote", str(logs.output))
        self.assertNotIn("SECRET", str(logs.output))

    async def test_repair_exhaustion_is_distinct_and_never_dispatches_siblings(self):
        requests = []

        def handle(request):
            requests.append(request)
            return sse(CHAT, [choice({"tool_calls": [
                {"index": i, "type": "function", "id": str(i),
                 "function": {"name": "lookup", "arguments": args}}
                for i, args in enumerate(["{}", "[]"])]}, "tool_calls")])

        async with sdk_client(CHAT, handle) as client:
            storage = chat.InMemoryMessageStorage()
            lookup = AsyncMock()
            agent = chat.AgentChatFlowTests()._build_agent(storage, ModelClient(client, "test", CHAT),
                                                           tools={"lookup": lookup})
            agent.tool_manager.cached_tool_specs = [LOOKUP]
            agent.tool_executor = ToolExecutor(agent.tool_manager, storage, client)
            events = [e async for e in agent.chat_events(user_message="check", user_id="alice", stream=True)]
        self.assertEqual(len(requests), 3)
        lookup.assert_not_awaited()
        error = next(e for e in events if e["type"] == "error")
        self.assertEqual(error["error_code"], "invalid_tool_arguments")
        self.assertIn(error["error_id"], error["error"])
        self.assertIn("No tools ran in this step", error["error"])

    async def test_schema_correction_survives_transport_retry_without_replaying_responses(self):
        spec = {"type": "function", "function": {"name": "lookup", "parameters": {
            "type": "object", "required": ["q"], "properties": {"q": {"type": "string"}}}}}
        history = [result_item("old", '{"q":"one","page":1}'),
                   {"type": "function_call_output", "call_id": "old", "output": "done"}]
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            args = '{"q":42}' if len(requests) == 1 else '{"page":1, "q":"one"}'
            return sse(RESPONSES, [{"type": "response.completed", "response": {
                "status": "completed", "output": [result_item("new", args)]}}])

        async with sdk_client(RESPONSES, handle) as client:
            model = ModelClient(client, "test", RESPONSES)
            create = model._create_response
            attempts = []

            async def interrupted(*args, **kwargs):
                attempts.append(args[2])
                if len(attempts) == 2:
                    raise ConnectionError("disconnected")
                return await create(*args, **kwargs)

            model._create_response = interrupted
            events = [e async for e in model.model_turn_events(history, [spec], "base", stream=True)]
        self.assertEqual([e.type for e in events], ["error"])
        self.assertEqual(events[0].error.code, "tool_replay_blocked")
        self.assertEqual(len(attempts), 4)
        self.assertEqual(attempts[1], attempts[2])
        self.assertIn("schema_type", requests[1]["instructions"])
        self.assertIn("duplicate_action", requests[2]["instructions"])

    async def test_atomic_nonstream_tool_validation(self):
        for api in (CHAT, RESPONSES, ANTHROPIC):
            for invalid in ("duplicate", "missing_id", "missing_name", "array", "absent_args", "unoffered", "bad_stop"):
                with self.subTest(api=api, invalid=invalid):
                    good = result_item()
                    bad = result_item("a" if invalid == "duplicate" else "b")
                    if invalid == "missing_id":
                        bad.pop("call_id")
                    if invalid == "missing_name":
                        bad["name"] = ""
                    if invalid == "array":
                        bad["arguments"] = "[]"
                    if invalid == "absent_args":
                        bad.pop("arguments")
                    if invalid == "unoffered":
                        bad["name"] = "not_offered"
                    payload = success_response(api, "preface").json()
                    items = [good, bad]
                    if api == RESPONSES:
                        payload["output"].extend(items)
                        if invalid == "bad_stop":
                            payload["status"] = "incomplete"
                    elif api == CHAT:
                        first = payload["choices"][0]
                        first["finish_reason"] = "stop" if invalid == "bad_stop" else "tool_calls"
                        first["message"]["tool_calls"] = [
                            {"type": "function", "id": it.get("call_id"), "function": {
                                "name": it["name"], "arguments": it.get("arguments")}} for it in items]
                    else:
                        payload["stop_reason"] = "end_turn" if invalid == "bad_stop" else "tool_use"
                        payload["content"].extend({"type": "tool_use", "id": it.get("call_id"), "name": it["name"],
                            "input": json.loads(it.get("arguments", "null"))} for it in items)
                    repairable = invalid in ("array", "absent_args")
                    events = await self.events(api, httpx.Response(200, json=payload), stream=False,
                                               expected_requests=3 if repairable else 1)
                    if repairable:
                        self.assertEqual(events[-1].error.code, "invalid_tool_arguments")
                    self.assertEqual([e.type for e in events], ["text", "error"])
                    self.assertEqual(events[0].delta, "preface")

    async def test_anthropic_requires_closed_tool_block_valid_json_and_both_stop_events(self):
        tool = {"type": "tool_use", "id": "a", "name": "lookup", "input": {}}
        valid = block_events(0, tool)
        truncated = block_events(0, tool, {"type": "input_json_delta", "partial_json": '{"x":'})
        for events in (
            valid, valid + message_end("tool_use")[:1], valid + [{"type": "message_stop"}],
            valid[:-1] + message_end("tool_use"), truncated + message_end("tool_use"),
            truncated + message_end("max_tokens"), valid + message_end("pause_turn"),
            valid + message_end("model_context_window_exceeded"),
        ):
            with self.subTest(events=events):
                result = await self.events(ANTHROPIC, sse(ANTHROPIC, events),
                                           expected_requests=3 if events == truncated + message_end("tool_use") else 1)
                self.assertEqual([e.type for e in result], ["error"])
        result = await self.events(ANTHROPIC, sse(ANTHROPIC, valid + message_end("tool_use")))
        self.assertEqual(result[0].tool_calls[0].arguments, "{}")

    async def test_refusal_or_filter_blocks_tools_across_protocols(self):
        for api in (CHAT, RESPONSES, ANTHROPIC):
            payload = success_response(api, "preface").json()
            if api == CHAT:
                payload["choices"][0]["message"]["refusal"] = "declined"
                frames = [choice({"refusal": "declined"}), choice({}, "stop")]
            elif api == RESPONSES:
                payload["output"][0]["content"].append({"type": "refusal", "refusal": "declined"})
                frames = [{"type": "response.completed", "response": payload}]
            else:
                payload["stop_reason"] = "refusal"
                frames = message_end("refusal")
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    response = sse(api, frames) if stream else httpx.Response(200, json=payload)
                    events = await self.events(api, response, stream=stream)
                    self.assertEqual(events[-1].error.code, "model_refused")
                    self.assertFalse(any(e.type == "tool_calls" for e in events))

    async def test_update_is_offered_and_returned_to_each_provider(self):
        for api in (CHAT, RESPONSES, ANTHROPIC):
            with self.subTest(api=api):
                requests = []
                args = {"text": "Checking."}

                def handle(request):
                    requests.append(json.loads(request.content))
                    if len(requests) > 1:
                        return success_response(api, "Done.")
                    payload = success_response(api, "unpublished").json()
                    if api == CHAT:
                        first = payload["choices"][0]
                        first["finish_reason"] = "tool_calls"
                        first["message"]["tool_calls"] = [{"type": "function", "id": "note",
                            "function": {"name": "send_update", "arguments": json.dumps(args)}}]
                    elif api == RESPONSES:
                        payload["output"].append(result_item("note", json.dumps(args), "send_update"))
                    else:
                        payload["stop_reason"] = "tool_use"
                        payload["content"].append({"type": "tool_use", "id": "note",
                                                   "name": "send_update", "input": args})
                    return httpx.Response(200, json=payload)

                async with sdk_client(api, handle) as client:
                    storage = chat.InMemoryMessageStorage()
                    agent = chat.AgentChatFlowTests()._build_agent(storage, ModelClient(client, "test", api))
                    agent.tool_executor = ToolExecutor(agent.tool_manager, storage, client)
                    events = [e async for e in agent.chat_events("Check", user_id="alice")]
                self.assertEqual([e["content"] for e in events if e["type"] == "message_done"],
                                 ["Checking.", "Done."])
                self.assertEqual(len(requests), 2)
                self.assertIn("send_update", [t.get("function", t)["name"] for t in requests[0]["tools"]])
                if api == CHAT:
                    self.assertEqual(
                        next(m for m in requests[1]["messages"] if m.get("tool_call_id") == "note")[
                            "tool_call_id"
                        ],
                        "note",
                    )
                elif api == RESPONSES:
                    self.assertEqual(
                        next(m for m in requests[1]["input"] if m.get("call_id") == "note")["call_id"],
                        "note",
                    )
                else:
                    self.assertEqual(requests[1]["messages"][-1]["content"][0]["tool_use_id"], "note")

    async def test_second_request_replays_final_items_and_correlated_tool_outputs(self):
        reasoning = {"type": "reasoning", "id": "r", "summary": [], "encrypted_content": "sealed"}
        preface = {"type": "message", "id": "m", "role": "assistant", "phase": "commentary",
                   "status": "completed", "content": [{"type": "output_text", "text": "checking", "annotations": []}]}
        ordered = [reasoning, result_item("a"), preface, result_item("b", '{"value":null}')]
        blocks = [{"type": "thinking", "thinking": "", "signature": "signature"},
                  {"type": "tool_use", "id": "a", "name": "lookup", "input": {}},
                  {"type": "redacted_thinking", "data": "sealed"},
                  {"type": "tool_use", "id": "b", "name": "lookup", "input": {"value": None}}]
        for api in (CHAT, RESPONSES, ANTHROPIC):
            with self.subTest(api=api):
                if api == CHAT:
                    frames = [choice({"reasoning_content": "plan"}),
                              choice({"content": "ignore"}, finish="length", index=1),
                              choice({"tool_calls": [{"index": i, "id": it["call_id"], "type": "function",
                                  "function": {"name": "lookup", "arguments": it["arguments"]}}
                                  for i, it in enumerate([ordered[1], ordered[3]])]}, "tool_calls"),
                              {"choices": [], "usage": {"total_tokens": 12}}]
                elif api == RESPONSES:
                    early = {**reasoning, "encrypted_content": None, "status": "in_progress"}
                    frames = [{"type": "response.output_item.added", "output_index": 0, "item": early},
                              {"type": "response.output_item.added", "output_index": 1,
                               "item": {**ordered[1], "arguments": "", "status": "in_progress"}},
                              {"type": "response.output_item.done", "output_index": 0, "item": reasoning},
                              {"type": "response.completed", "response": {"status": "completed", "output": ordered}}]
                else:
                    frames = []
                    for i, block in enumerate(blocks):
                        frames.extend(block_events(i, block))
                    frames += message_end("tool_use")
                requests = []
                def handle(request):
                    requests.append(json.loads(request.content))
                    return sse(api, frames) if len(requests) == 1 else stream_text(api, "done")

                async with sdk_client(api, handle) as client:
                    storage = chat.InMemoryMessageStorage()
                    model = ModelClient(client, "test", api, provider_name=PROVIDER_DEEPSEEK if api == CHAT else None)
                    lookup = AsyncMock(return_value="found")
                    lookup.retry_safety = "read_only"
                    agent = chat.AgentChatFlowTests()._build_agent(storage, model, tools={"lookup": lookup})
                    agent.tool_manager.cached_tool_specs = [LOOKUP]
                    agent.tool_executor = ToolExecutor(agent.tool_manager, storage, client)
                    events = [e async for e in agent.chat_events(user_message="check", user_id="alice", stream=True)]
                    self.assertEqual([e["content"] for e in events if e.get("phase") == "final"], ["done"])
                    self.assertEqual(lookup.await_count, 2)
                    self.assertEqual(len(requests), 2)
                    second = requests[1]
                    if api == RESPONSES:
                        replayed = [
                            item for item in second["input"]
                            if item.get("type") in {"reasoning", "function_call", "message"}
                        ]
                        self.assertEqual(replayed[-4:], ordered)
                        self.assertEqual(
                            [it["call_id"] for it in second["input"] if it.get("type") == "function_call_output"],
                            ["a", "b"],
                        )
                    elif api == ANTHROPIC:
                        self.assertEqual(second["messages"][-2]["content"], blocks)
                        tool_results = [
                            item for item in second["messages"][-1]["content"]
                            if item.get("type") == "tool_result"
                        ]
                        self.assertEqual([it["tool_use_id"] for it in tool_results], ["a", "b"])
                    else:
                        assistant = next(
                            message for message in second["messages"]
                            if message.get("role") == "assistant" and message.get("reasoning_content")
                        )
                        self.assertEqual(assistant["reasoning_content"], "plan")
                        self.assertEqual(
                            [m["tool_call_id"] for m in second["messages"] if m.get("tool_call_id")],
                            ["a", "b"],
                        )

    async def test_incomplete_stream_cannot_execute_a_tool_or_finish_the_turn_silently(self):
        for name in ("lookup", "finish_without_reply"):
            for api in (CHAT, RESPONSES, ANTHROPIC):
                with self.subTest(name=name, api=api):
                    if api == CHAT:
                        frames = [choice({"tool_calls": [{"index": 0, "type": "function", "id": "a",
                                   "function": {"name": name, "arguments": "{}"}}]}, "length")]
                    elif api == RESPONSES:
                        item = result_item(name=name)
                        frames = [{"type": "response.output_item.done", "item": item, "output_index": 0},
                                  {"type": "response.incomplete", "response": {"status": "incomplete", "output": [item]}}]
                    else:
                        frames = block_events(0, {"type": "tool_use", "name": name, "id": "a", "input": {}})
                        frames += message_end("max_tokens")
                    requests = []

                    def handle(request):
                        requests.append(request)
                        return sse(api, frames)

                    async with sdk_client(api, handle) as client:
                        agent = chat.AgentChatFlowTests()._build_agent(
                            chat.InMemoryMessageStorage(), ModelClient(client, "test", api))
                        agent.tool_manager.cached_tool_specs = [LOOKUP]
                        events = [e async for e in agent.chat_events("check", user_id="alice", stream=True)]
                        self.assertEqual([e["type"] for e in events], ["accepted", "error", "done"])
                        self.assertNotIn("output", events[-1])
                        self.assertFalse(agent.tool_executor.seen_input_messages)
                        self.assertEqual(len(requests), 1)


    async def test_mixed_tool_batch_with_unsupported_call_is_rejected(self):
        for api in (RESPONSES, ANTHROPIC):
            with self.subTest(api=api):
                payload = success_response(api, "working").json()
                if api == RESPONSES:
                    payload["output"].extend([result_item(), {"type": "custom_tool_call", "call_id": "b",
                                                              "name": "custom", "input": "data"}])
                else:
                    payload["stop_reason"] = "tool_use"
                    payload["content"].extend([
                        {"type": "tool_use", "id": "a", "name": "lookup", "input": {}},
                        {"type": "server_tool_use", "id": "b", "name": "web_search", "input": {}},
                    ])
                events = await self.events(api, httpx.Response(200, json=payload), stream=False)
                self.assertEqual([e.type for e in events], ["text", "error"])
                self.assertEqual(events[-1].error.details, "unsupported_tool_call")

    async def test_rejected_projection_retains_private_repair_input_only(self):
        from xagent.core.journal import JournalLLMService, ProjectionRejected
        draft = '{"notes":"private draft","relationships":{}}'
        async with sdk_client(CHAT, lambda _: success_response(CHAT, draft)) as client:
            service = JournalLLMService(client=client)
            service._model_client = ModelClient(client, "test", CHAT)
            with self.assertLogs("xagent.core.handlers.model", level="WARNING") as logs:
                with self.assertRaises(ProjectionRejected) as error:
                    await service.update_memory_projections(messages=[{"id": 1}], participants=[],
                        existing_cards={}, existing_notes=[], related_notes=[])
        self.assertEqual(error.exception.draft, draft)
        self.assertIn("notes", str(error.exception))
        self.assertNotIn("private draft", str(logs.output))

    async def test_legacy_call_exposes_truncated_text_only_on_error(self):
        async with sdk_client(CHAT, lambda _: incomplete(CHAT, "half")) as client:
            kind, error = await ModelClient(client, "test", CHAT).call([], None)
        self.assertEqual(kind, ReplyType.ERROR)
        self.assertEqual((error.partial_text, error.details), ("half", "length"))

    async def test_sparse_responses_stream_needs_every_final_item(self):
        item = result_item()
        done = {"type": "response.output_item.done", "output_index": 0, "item": item}
        end = {"type": "response.completed", "response": {"status": "completed"}}
        for frames in ([{**done, "output_index": 1}, end],
                       [{**done, "type": "response.output_item.added"}, end],
                       [done, {"type": "response.failed", "response": {"status": "failed"}}],
                       [done, {"type": "response.completed", "response": {"status": "completed", "output": []}}]):
            with self.subTest(frames=frames):
                events = await self.events(RESPONSES, sse(RESPONSES, frames))
                self.assertEqual([e.type for e in events], ["error"])

class FormatFallbackTests(unittest.IsolatedAsyncioTestCase):
    fmt = {"type": "json_schema", "json_schema": {"name": "decision", "strict": True, "schema": {
        "type": "object", "properties": {"reply": {"type": "boolean"}}, "required": ["reply"],
        "additionalProperties": False,
    }}}

    async def run_fallback(self, api, error, answer, *, allowed=True, stream=False, tools=None):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", **error}})
            return stream_text(api, answer) if stream else success_response(api, answer)

        async with sdk_client(api, handle) as client:
            model = ModelClient(client, "test", api)
            events = [e async for e in model.model_turn_events(
                [], tools, stream=stream, response_format=self.fmt, allow_format_fallback=allowed)]
        return events, requests

    async def test_only_explicit_capability_errors_may_downgrade(self):
        for api, param in ((CHAT, "response_format"), (RESPONSES, "text.format"), (ANTHROPIC, "output_config.format")):
            unsupported = {"message": f"{param} is not supported by this model"}
            for error, allowed, tools in (
                ({"code": "invalid_json_schema", "param": param, "message": "Invalid schema for " + param}, True, None),
                ({"param": param + ".schema", "message": "unsupported parameter: " + param}, True, None),
                ({"param": "output_config.effort", "message": "output_config.effort is not supported"}, True, None),
                (unsupported, False, None), (unsupported, True, [LOOKUP]),
            ):
                with self.subTest(api=api, error=error, allowed=allowed, tools=bool(tools)):
                    events, requests = await self.run_fallback(api, error, "{}", allowed=allowed, tools=tools)
                    self.assertEqual([e.type for e in events], ["error"])
                    self.assertEqual(len(requests), 1)

    async def test_fallback_validates_full_schema_before_releasing_stream_or_text(self):
        for api, param in ((CHAT, "response_format"), (RESPONSES, "text.format"), (ANTHROPIC, "output_config.format")):
            for stream in (True, False):
                for answer in ('{"reply":true}', '{"reply":"true"}', "plain text"):
                    with self.subTest(api=api, stream=stream, answer=answer):
                        events, requests = await self.run_fallback(api, {"message": f"{param} is not supported"},
                                                                   answer, stream=stream)
                        self.assertEqual(len(requests), 2)
                        format_container = param.split(".")[0]
                        first = dict(requests[0])
                        self.assertIn(format_container, first)
                        del first[format_container]
                        self.assertEqual(first, requests[1])
                        if answer == '{"reply":true}':
                            self.assertEqual([(e.type, e.delta) for e in events], [("delta" if stream else "text", answer)])
                        else:
                            self.assertEqual([e.type for e in events], ["error"])
                            self.assertEqual(events[-1].error.code, "invalid_structured_output")
