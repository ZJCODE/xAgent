import asyncio
from ..context.diagnostics import provider_request, provider_tool_delta, provider_usage
import copy
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Optional, Union

import jsonschema
from anthropic import AsyncAnthropic, Timeout as AnthropicTimeout
from openai import AsyncOpenAI, AsyncStream, Timeout as OpenAITimeout
from referencing import Registry
from tenacity import AsyncRetrying, retry_if_exception, wait_exponential

from ..config import AgentConfig, ReplyType
from ..errors import is_retryable_model_exception, model_error_code_from_exception
from ..providers import (
    MODEL_API_ANTHROPIC_MESSAGES,
    MODEL_API_OPENAI_CHAT_COMPLETIONS,
    MODEL_API_OPENAI_RESPONSES,
    PROVIDER_DEEPSEEK,
    PROVIDER_OPENAI,
    PROVIDER_QWEN,
    ReasoningConfig,
    default_model_max_tokens,
    normalize_model_api as normalize_provider_model_api,
    normalize_provider_name,
)


logger = logging.getLogger(__name__)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    value = getattr(obj, name, default)
    if value is not default:
        return value
    model_extra = getattr(obj, "model_extra", None)
    if isinstance(model_extra, dict) and name in model_extra:
        return model_extra.get(name, default)
    return value


@dataclass
class ChatToolCall:
    """Provider-neutral function tool call used internally by the agent loop."""

    call_id: str
    name: str
    arguments: str
    assistant_content: Optional[str] = None
    reasoning_content: Optional[str] = None
    content_blocks: Optional[list[dict]] = None
    response_items: Optional[list[dict]] = None
    type: str = "function"

    @classmethod
    def for_execution(cls, raw: Any) -> "ChatToolCall":
        """Accept model calls and legacy flat or nested tool arguments."""
        if isinstance(raw, cls) and raw.call_id:
            return raw
        function = _field(raw, "function")
        arguments = _field(raw, "arguments")
        return cls(
            call_id=_field(raw, "call_id") or _field(raw, "id") or "call_0",
            name=_field(raw, "name") or _field(function, "name") or "",
            arguments=arguments if arguments is not None else _field(function, "arguments") or "{}",
            assistant_content=_field(raw, "assistant_content"),
            reasoning_content=_field(raw, "reasoning_content"),
            content_blocks=_field(raw, "content_blocks"),
            response_items=_field(raw, "response_items"),
        )

    def as_chat_function(self) -> dict:
        return {
            "id": self.call_id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments or "{}"},
        }

    @classmethod
    def from_raw(
        cls,
        raw_tool_call: Any,
        reasoning_content: Optional[str] = None,
        assistant_content: Optional[str] = None,
    ) -> "ChatToolCall":
        function = _field(raw_tool_call, "function") or {}
        return cls(
            call_id=_field(raw_tool_call, "id") or "",
            name=_field(function, "name") or "",
            arguments=_field(function, "arguments") or "",
            assistant_content=assistant_content,
            reasoning_content=reasoning_content,
            type=_field(raw_tool_call, "type") or "function",
        )

    @classmethod
    def from_anthropic_block(
        cls,
        raw_tool_block: Any,
        content_blocks: Optional[list[dict]] = None,
        assistant_content: Optional[str] = None,
    ) -> "ChatToolCall":
        return cls(
            call_id=_field(raw_tool_block, "id") or "",
            name=_field(raw_tool_block, "name") or "",
            arguments=json.dumps(_field(raw_tool_block, "input"), ensure_ascii=False),
            assistant_content=assistant_content,
            content_blocks=content_blocks,
            type="function",
        )

    @classmethod
    def from_responses_item(
        cls,
        raw_tool_call: Any,
        response_items: Optional[list[dict]] = None,
        assistant_content: Optional[str] = None,
    ) -> "ChatToolCall":
        return cls(
            call_id=_field(raw_tool_call, "call_id") or "",
            name=_field(raw_tool_call, "name") or "",
            arguments=_field(raw_tool_call, "arguments") or "",
            assistant_content=assistant_content,
            response_items=response_items,
            type="function",
        )


@dataclass(frozen=True)
class ModelErrorEvent:
    """Provider-neutral model error payload for internal handling."""

    code: str
    message: str
    details: Optional[str] = None
    partial_text: str = field(default="", repr=False)


class _TurnOutputError(ValueError):
    """A provider turn cannot be accepted or dispatched."""

    def __init__(self, reason: str, code: str = "model_incomplete"):
        super().__init__(reason)
        self.code = code
        self.partial_text = ""


class _InvalidArguments(_TurnOutputError):
    def __init__(self, problem, arguments, position=None, *, json_issue=None):
        super().__init__("invalid_tool_arguments", "invalid_tool_arguments")
        self.problem = problem
        self.length = len(arguments) if isinstance(arguments, str) else 0
        self.position = position
        self.json_issue = json_issue
        self.names = []
        self.index = 0


def _reject_json_constant(value: str):
    raise ValueError(f"Invalid JSON constant {value}")


def _json_issue(exc: json.JSONDecodeError) -> str:
    # Keep diagnostics useful without logging arguments or decoder excerpts.
    if exc.pos == len(exc.doc):
        return "unexpected_end"
    if exc.msg == "Expecting value":
        token = exc.doc[exc.pos]
        if token in "'“”‘’":
            return "non_json_quote"
        if token.isalpha():
            return "bare_word"
        return "expected_value"
    if exc.msg.startswith("Unterminated string"):
        return "unterminated_string"
    if exc.msg.startswith("Invalid \\"):
        return "invalid_escape"
    return "syntax_error"


def _tool_arguments(arguments: str) -> dict:
    try:
        value = json.loads(arguments, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise _InvalidArguments("malformed_json", arguments, exc.pos, json_issue=_json_issue(exc)) from None
    except (TypeError, ValueError, RecursionError):
        raise _InvalidArguments("invalid_json", arguments) from None
    if not isinstance(value, dict):
        raise _InvalidArguments("expected_object", arguments)
    return value


def _terminal_error(reason: Optional[str]) -> _TurnOutputError:
    if reason in {"refusal", "content_filter"}:
        return _TurnOutputError(reason, "model_refused")
    if reason in {"failed", "error", "insufficient_system_resource"}:
        return _TurnOutputError(reason, "model_call_failed")
    return _TurnOutputError(reason or "missing_terminal")


def _check_stop(reason: Optional[str], has_calls: bool, *,
                text_stops: tuple[str, ...], tool_stop: str) -> None:
    if reason not in (*text_stops, tool_stop):
        raise _terminal_error(reason)
    if (reason == tool_stop) != has_calls:
        raise _TurnOutputError("tool_stop_mismatch", "invalid_tool_call")


def _validate_tool_batch(calls: list[ChatToolCall], specs: Optional[list]) -> None:
    functions = (_field(spec, "function") or spec for spec in specs or [])
    offered = {_field(fn, "name"): _field(fn, "parameters") or _field(fn, "input_schema")
               for fn in functions}
    seen = set()
    for call in calls:
        if (call.type != "function" or not isinstance(call.call_id, str) or not call.call_id.strip()
                or not isinstance(call.name, str) or not call.name.strip() or call.call_id in seen):
            raise _TurnOutputError("invalid_tool_identity", "invalid_tool_call")
        if call.name not in offered:
            raise _TurnOutputError("unrequested_tool", "invalid_tool_call")
        seen.add(call.call_id)
    # Reject bad identities before considering a repair of any sibling.
    for index, call in enumerate(calls):
        try:
            arguments = _tool_arguments(call.arguments)
            schema = offered[call.name]
            if schema:
                validator = jsonschema.Draft202012Validator(schema, registry=Registry())
                violation = next(validator.iter_errors(arguments), None)
                if violation:
                    # ValidationError.message may include secrets from the instance.
                    raise _InvalidArguments(f"schema_{violation.validator}", call.arguments)
        except _InvalidArguments as exc:
            exc.names = [c.name for c in calls]
            exc.index = index
            raise


def _action_key(call: ChatToolCall):
    args = _tool_arguments(call.arguments)
    if call.name == "run_command":
        # A new call ID or timeout does not make a shell command a new action.
        args = {"command": args.get("command"), "cwd": args.get("working_directory") or "."}
        if isinstance(args["command"], str):
            args["command"] = args["command"].strip()
    return call.name, json.dumps(args, sort_keys=True, separators=(",", ":"))


def _completed_actions(messages):
    start = next((i for i, m in enumerate(messages)
                  if _field(m, "name") == AgentConfig.CURRENT_TASK_NAME), 0)
    history = messages[start:]
    ids = {_field(m, "tool_call_id") or _field(m, "call_id") for m in history
           if _field(m, "role") == "tool" or _field(m, "type") == "function_call_output"}
    keys = set()
    for message in history:
        calls = [message] if _field(message, "type") == "function_call" else _field(message, "tool_calls")
        for raw in calls or []:
            call = ChatToolCall.for_execution(raw)
            if call.call_id in ids:
                try:
                    keys.add(_action_key(call))
                except _InvalidArguments:
                    pass  # Legacy history can contain malformed arguments.
    return ids, keys


class _ToolRepair:
    """Request-local corrections. Only an unexecuted batch may be replaced."""

    limit = 2

    def __init__(self, client, messages, instructions):
        self.client = client
        self.messages = messages
        self.original = self.instructions = instructions
        self.attempt = 0

    def retry(self, error):
        name = error.names[error.index]
        logger.warning(
            "Tool batch rejected provider=%s model=%s tool=%s index=%d reason=%s "
            "argument_chars=%d json_position=%s correction=%d/%d%s",
            self.client.provider_name, self.client.model, name, error.index,
            error.problem, error.length, error.position, self.attempt, self.limit,
            f" json_issue={error.json_issue}" if error.json_issue else "",
        )
        if self.attempt >= self.limit:
            if error.problem == "duplicate_action":
                raise _TurnOutputError("duplicate_action", "tool_replay_blocked") from None
            raise error
        self.attempt += 1
        location = f" at character offset {error.position}" if error.position is not None else ""
        feedback = (
            f"Tool correction {self.attempt}/{self.limit}. Call {error.index + 1} ({name}) "
            f"was rejected: {error.problem}{location}. No calls in that batch ran. "
            "You may call any tool; do not repeat an action that already ran. "
            "Use double quotes and escape newlines, quotes and backslashes. "
            "Use existing tool results. Never repeat completed actions or earlier commentary. "
            "If nothing remains, answer directly."
        )
        if isinstance(self.original, list):
            self.instructions = [*self.original, {"role": "system", "content": feedback}]
        else:
            self.instructions = ((self.original or "") + "\n\n" + feedback).strip()

    def check(self, calls):
        if not self.attempt or not calls:
            return
        ids, keys = _completed_actions(self.messages)
        for index, call in enumerate(calls):
            key = _action_key(call)
            if call.call_id in ids or key in keys:
                error = _InvalidArguments("duplicate_action", call.arguments)
                error.names = [c.name for c in calls]
                error.index = index
                raise error
            keys.add(key)


def _requires_json(fmt: Optional[dict]) -> bool:
    return bool(fmt and fmt.get("type") in {"json_schema", "json_object"})


class _EmptyModelResponseError(RuntimeError):
    """A parsed response had no visible answer or supported tool call."""

    def __init__(self, details: dict, *, retryable: bool):
        super().__init__(f"No valid output from model response (finish_reason={details['finish_reason']}).")
        self.details = details
        self.retryable = retryable


def _model_error_event(exc: BaseException, *, stream: bool = False) -> ModelErrorEvent:
    if isinstance(exc, _TurnOutputError):
        return ModelErrorEvent(code=exc.code, message="Model output could not be accepted.",
                               details=str(exc), partial_text=exc.partial_text)
    if isinstance(exc, _EmptyModelResponseError):
        return ModelErrorEvent(
            code="empty_model_response",
            message="No valid output from model response.",
            details=json.dumps(exc.details, ensure_ascii=False),
        )
    code = model_error_code_from_exception(exc)
    if stream and code == "model_call_failed":
        code = "model_stream_failed"
    return ModelErrorEvent(
        code=code,
        message="Model stream failed." if stream else "Model call failed.",
        details=str(exc),
    )


@dataclass
class ModelStreamEvent:
    """Provider-neutral streaming event emitted by a single model response."""

    type: str
    delta: str = ""
    tool_calls: list[ChatToolCall] = field(default_factory=list)
    error: Optional[ModelErrorEvent] = None
    final_answer: bool = False


class ModelClient:
    """Handles model calls across Responses, Chat Completions, and Anthropic Messages."""

    def __init__(
        self,
        client: Any,
        model: str,
        model_api: str = MODEL_API_OPENAI_CHAT_COMPLETIONS,
        max_tokens: Optional[int] = None,
        provider_name: str = PROVIDER_OPENAI,
        reasoning: Optional[ReasoningConfig] = None,
        request_timeout: Optional[float] = None,
    ):
        self.request_timeout = (
            AgentConfig.MODEL_REQUEST_TIMEOUT_SECONDS if request_timeout is None else request_timeout
        )
        if self.request_timeout <= 0:
            raise ValueError("Model request timeout must be positive")
        # Each SDK exports the timeout type accepted by its HTTP transport
        # (httpx or httpx2). Keep the original client for independent search calls.
        timeout_type = AnthropicTimeout if isinstance(client, AsyncAnthropic) else OpenAITimeout
        self.client = (
            client.with_options(
                max_retries=0,
                timeout=timeout_type(self.request_timeout, connect=min(5.0, self.request_timeout)),
            )
            if isinstance(client, (AsyncOpenAI, AsyncAnthropic))
            else client
        )
        self.model = model
        self.provider_name = normalize_provider_name(provider_name) or PROVIDER_OPENAI
        self.model_api = normalize_provider_model_api(model_api or MODEL_API_OPENAI_CHAT_COMPLETIONS)
        if isinstance(self.client, AsyncOpenAI):
            # The SDK imports its resources lazily. Do this at agent startup,
            # before the first message is waiting. No request is sent here.
            _ = (self.client.responses if self.model_api == MODEL_API_OPENAI_RESPONSES
                 else self.client.chat.completions)
        self.max_tokens = default_model_max_tokens(self.provider_name) if max_tokens is None else max_tokens
        self.reasoning = reasoning

    async def call(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]] = None,
        *,
        response_format: Optional[dict] = None,
        allow_format_fallback: bool = False,
    ) -> tuple[ReplyType, object]:
        """
        Call the AI model with prepared messages.

        Args:
            messages: Input message list (user/assistant/tool content only).
            tool_specs: Tool specifications for the model.
            instructions: Static behavioural instructions (system prompt).
            response_format: Optional structured output schema/format specification.
            allow_format_fallback: Allow local validation when the endpoint rejects the format.
        Returns:
            Tuple of (ReplyType, response_object).
        """
        try:
            text, calls = await self._request_output(
                messages,
                tool_specs,
                instructions=instructions,
                response_format=response_format, allow_format_fallback=allow_format_fallback,
            )
            if calls:
                return ReplyType.TOOL_CALL, calls
            if text.strip():
                return ReplyType.SIMPLE_REPLY, text
            logger.warning("%s response contains no valid output", self.model_api)
            return ReplyType.ERROR, self._empty_output_error()
        except _TurnOutputError as exc:
            logger.warning("Model output rejected: %s", exc)
            return ReplyType.ERROR, _model_error_event(exc)
        except Exception as e:
            logger.exception("Model call failed: %s", e)
            return ReplyType.ERROR, _model_error_event(e)

    def _retries(self, can_retry: Callable[[], bool] = lambda: True) -> AsyncRetrying:
        return AsyncRetrying(
            stop=lambda state: state.attempt_number >= AgentConfig.RETRY_ATTEMPTS,
            wait=wait_exponential(
                multiplier=1, min=AgentConfig.RETRY_MIN_WAIT, max=AgentConfig.RETRY_MAX_WAIT,
            ),
            retry=retry_if_exception(lambda exc: can_retry() and (
                exc.retryable if isinstance(exc, _EmptyModelResponseError)
                else is_retryable_model_exception(exc)
            )),
            reraise=True,
        )

    @staticmethod
    def _is_unsupported_response_format_error(exc: BaseException, parameter: str) -> bool:
        if getattr(exc, "status_code", None) not in (400, 422):
            return False
        body = getattr(exc, "body", None) or {}
        error = _field(body, "error") or body
        code = _field(error, "code")
        param = _field(error, "param")
        if param and param not in {parameter, parameter + ".type"}:
            return False
        detail = str(_field(error, "message") or exc).lower()
        if code == "invalid_json_schema" or "invalid schema" in detail or "invalid json schema" in detail:
            return False
        if param and code in {"unsupported_parameter", "unknown_parameter"}:
            return True
        # Require an explicit capability rejection tied to the format itself.
        # A schema keyword or another output_config field may be unsupported.
        detail = detail.translate(str.maketrans("", "", "'\"’`"))
        target = rf"(?:{re.escape(parameter)}(?:\.type)?|json_schema|json_object)"
        return bool(re.search(
            rf"(?<![\w.]){target} (?:is |are )?(?:unsupported|not supported)\b|"
            rf"(?:does not support|unknown parameter:|unsupported parameter:)\s+{target}(?![\w.])",
            detail,
        ))

    @staticmethod
    def _validate_structured_output(text: str, fmt: dict) -> None:
        try:
            value = json.loads(text, parse_constant=_reject_json_constant)
            if fmt.get("type") == "json_schema":
                jsonschema.validate(value, fmt["json_schema"]["schema"], registry=Registry())
            elif fmt.get("type") == "json_object" and not isinstance(value, dict):
                raise ValueError("expected a JSON object")
        except (ValueError, KeyError, jsonschema.ValidationError, jsonschema.SchemaError) as exc:
            error = _TurnOutputError("invalid_structured_output", "invalid_structured_output")
            # Keep rejected drafts internal to the projection repair path. Never log model text.
            if fmt.get("json_schema", {}).get("name") == "memory_projection":
                error.partial_text = text
                if isinstance(exc, jsonschema.ValidationError):
                    # Dynamic keys can contain private display names or user identifiers.
                    path = ".".join(str(k) if isinstance(k, int) or k in {
                        "notes", "relationships", "title", "claims", "keys", "links", "id",
                        "body", "previous", "messages"} else "*" for k in exc.absolute_path)
                    error.args = (f"Invalid projection at {path or 'root'} ({exc.validator})",)
                elif isinstance(exc, json.JSONDecodeError):
                    error.args = (f"Invalid JSON at line {exc.lineno}, column {exc.colno}",)
            raise error from None

    async def _create_response(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]], *, stream: bool,
        response_format: Optional[dict] = None, allow_format_fallback: bool = False,
    ):
        if self.model_api == MODEL_API_ANTHROPIC_MESSAGES:
            create = self.client.messages.create
            build = self._build_anthropic_create_params
            parameter = "output_config.format"
        elif self.model_api == MODEL_API_OPENAI_RESPONSES:
            create = self.client.responses.create
            build = self._build_responses_create_params
            parameter = "text.format"
        else:
            create = self.client.chat.completions.create
            build = self._build_create_params
            parameter = "response_format"
        params = build(messages, tool_specs, instructions, stream, response_format=response_format)
        try:
            provider_request()
            return await create(**params)
        except Exception as exc:
            if not (allow_format_fallback and _requires_json(response_format)
                    and self._is_unsupported_response_format_error(exc, parameter)):
                raise
            fallback = build(messages, tool_specs, instructions, stream, response_format=None)
            if params == fallback:
                raise
            logger.info("Endpoint does not support %s; validating structured output locally", parameter)
            provider_request()
            return await create(**fallback)

    async def _request_output(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]] = None,
        *,
        response_format: Optional[dict] = None,
        allow_format_fallback: bool = False,
    ):
        repair = _ToolRepair(self, messages, instructions)
        while True:
            try:
                text, calls = await self._request_output_once(
                    messages, tool_specs, repair.instructions, response_format=response_format,
                    allow_format_fallback=allow_format_fallback,
                )
                repair.check(calls)
                return text, calls
            except _InvalidArguments as exc:
                repair.retry(exc)

    async def _request_output_once(
        self, messages, tool_specs, instructions, *, response_format, allow_format_fallback,
    ):
        empty_retries = 0
        async for attempt in self._retries():
            with attempt:
                response = await asyncio.wait_for(
                    self._create_response(
                        messages, tool_specs, instructions, stream=False, response_format=response_format,
                        allow_format_fallback=allow_format_fallback,
                    ),
                    timeout=self.request_timeout,
                )
                provider_usage(_field(response, "usage"))
                if self.model_api == MODEL_API_OPENAI_CHAT_COMPLETIONS:
                    choice = self._first_choice(response)
                    message = _field(choice, "message")
                    finish = _field(choice, "finish_reason")
                    text = self._extract_response_text(response)
                    if (finish in {"stop", "insufficient_system_resource"} and not text.strip()
                            and not _field(message, "tool_calls") and not _field(message, "refusal")):
                        error = self._empty_chat_response_error(response, text, attempt.retry_state.attempt_number)
                        if finish == "stop":
                            error.retryable = empty_retries == 0
                            empty_retries += 1
                        raise error
                text, calls = self._non_stream_output(response, self.model_api)
                if calls:
                    try:
                        _validate_tool_batch(calls, tool_specs)
                    except _TurnOutputError as exc:
                        exc.partial_text = text
                        raise
                if _requires_json(response_format) and not tool_specs:
                    self._validate_structured_output(text, response_format)
                return text, calls

    def _empty_chat_response_error(self, response, text: str, attempt: int) -> _EmptyModelResponseError:
        choice = self._first_choice(response)
        message = _field(choice, "message")
        usage = _field(response, "usage")
        finish_reason = _field(choice, "finish_reason")
        has_refusal = bool(_field(message, "refusal"))
        raw_tool_calls = _field(message, "tool_calls") or []
        details = {
            "provider": self.provider_name,
            "model": self.model,
            "response_id": _field(response, "id"),
            "finish_reason": finish_reason,
            "prompt_tokens": _field(usage, "prompt_tokens"),
            "completion_tokens": _field(usage, "completion_tokens"),
            "reasoning_tokens": _field(_field(usage, "completion_tokens_details"), "reasoning_tokens"),
            "text_chars": len(text),
            "reasoning_chars": len(_field(message, "reasoning_content") or ""),
            "tool_calls": 0,
            "raw_tool_calls": len(raw_tool_calls),
            "has_refusal": has_refusal,
            "max_tokens": self.max_tokens,
            "attempt": attempt,
        }
        logger.warning("Empty model response: %s", json.dumps(details, ensure_ascii=False))
        return _EmptyModelResponseError(
            details,
            retryable=(not has_refusal and not raw_tool_calls and
                       finish_reason in {None, "stop", "insufficient_system_resource"}),
        )

    async def _stream_with_repairs(self, repair: _ToolRepair, tool_specs, **kwargs):
        visible = False
        while True:
            events = self._stream_response_once(repair.messages, tool_specs, repair.instructions, **kwargs)
            buffered = []
            try:
                async for event in events:
                    if event.type == "tool_calls":
                        repair.check(event.tool_calls)
                        if not visible:
                            for part in buffered:
                                yield part
                        yield event
                        return
                    if repair.attempt and event.type == "delta":
                        buffered.append(event)
                    else:
                        visible |= event.type == "delta"
                        yield event
                for part in buffered:
                    yield part
                return
            except _InvalidArguments as exc:
                repair.retry(exc)
            finally:
                await events.aclose()

    async def _stream_response_once(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]],
        *,
        response_format: Optional[dict] = None,
        allow_format_fallback: bool = False,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        response = None
        events = None
        deadline = time.monotonic() + self.request_timeout
        try:
            response = await asyncio.wait_for(
                self._create_response(
                    messages, tool_specs, instructions, stream=True, response_format=response_format,
                    allow_format_fallback=allow_format_fallback,
                ),
                timeout=self.request_timeout,
            )
            if self.model_api == MODEL_API_ANTHROPIC_MESSAGES:
                events = self._iter_anthropic_turn_events(response)
            elif self.model_api == MODEL_API_OPENAI_RESPONSES:
                events = self._iter_responses_turn_events(response)
            else:
                events = self._iter_chat_turn_events(response)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError("Model stream attempt timed out")
                try:
                    event = await asyncio.wait_for(events.__anext__(), timeout=remaining)
                except StopAsyncIteration:
                    return
                if event.type == "tool_calls":
                    _validate_tool_batch(event.tool_calls, tool_specs)
                yield event
        finally:
            if events is not None:
                await events.aclose()
            close = getattr(response, "close", None) or getattr(response, "aclose", None)
            if callable(close):
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.debug("Could not close model stream", exc_info=True)

    async def model_turn_events(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]] = None,
        stream: bool = False,
        max_tokens: Optional[int] = None,
        reasoning: Optional[ReasoningConfig] = None,
        response_format: Optional[dict] = None,
        allow_format_fallback: bool = False,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        """Emit one model turn. Transport retries stop after the first visible event.

        Per-call budgets can reduce the configured ceiling without mutating the
        shared foreground client. Maintenance calls may also disable reasoning.
        """
        client = self
        if max_tokens is not None or reasoning is not None:
            client = copy.copy(self)
            if max_tokens is not None:
                if max_tokens <= 0:
                    raise ValueError("Model output budget must be positive")
                client.max_tokens = min(self.max_tokens, max_tokens)
            if reasoning is not None:
                client.reasoning = reasoning

        emitted = False
        try:
            if not stream:
                text, calls = await client._request_output(
                    messages, tool_specs, instructions, response_format=response_format,
                    allow_format_fallback=allow_format_fallback,
                )
                for event in client._completed_turn_events(text, calls):
                    yield event
                return

            # Preserve replay checks and the correction budget across transport retries.
            repair = _ToolRepair(client, messages, instructions)
            async for attempt in client._retries(lambda: not emitted):
                with attempt:
                    events = client._stream_with_repairs(
                        repair, tool_specs, response_format=response_format,
                        allow_format_fallback=allow_format_fallback,
                    )
                    structured = _requires_json(response_format) and not tool_specs
                    parts = []
                    try:
                        async for event in events:
                            emitted = True
                            if structured and event.type == "delta":
                                parts.append(event.delta)
                                continue
                            yield event
                            if event.type == "error":
                                return
                        if structured:
                            text = "".join(parts)
                            self._validate_structured_output(text, response_format)
                            yield ModelStreamEvent(type="delta", delta=text)
                    finally:
                        await events.aclose()
        except Exception as exc:
            if isinstance(exc, _TurnOutputError) and exc.partial_text and not (_requires_json(response_format) and not tool_specs):
                yield ModelStreamEvent(type="text", delta=exc.partial_text)
            logger.error("Model %s failed: %s", "stream" if stream else "call", exc,
                         exc_info=not isinstance(exc, (_TurnOutputError, _EmptyModelResponseError)))
            yield ModelStreamEvent(
                type="error",
                error=_model_error_event(exc, stream=True),
            )

    def _build_create_params(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]],
        stream: bool,
        *,
        response_format: Optional[dict] = None,
    ) -> dict:
        params = {
            "model": self.model,
            "stream": stream,
        }
        if stream:
            # Required for OpenAI to return usage on the final stream chunk so
            # Langfuse can record token/cost details for streamed generations.
            params["stream_options"] = {"include_usage": True}
        if tool_specs:
            params["tools"] = tool_specs
            params["tool_choice"] = "auto"
        elif response_format is not None:
            if self.provider_name == PROVIDER_OPENAI:
                params["response_format"] = response_format
            elif self.provider_name in {PROVIDER_DEEPSEEK, PROVIDER_QWEN}:
                params["response_format"] = {"type": "json_object"}
        if params.get("response_format", {}).get("type") == "json_object":
            # Object-only endpoints never see the schema that we validate locally.
            guidance = "Return a valid JSON object."
            if response_format.get("type") == "json_schema":
                schema = response_format["json_schema"]["schema"]
                guidance += " Match this JSON Schema exactly: " + json.dumps(schema, ensure_ascii=False)
            messages = [{"role": "system", "content": guidance}, *messages]
        params["messages"] = self._build_chat_messages(messages, instructions)
        if self.provider_name == PROVIDER_DEEPSEEK and self.model == "deepseek-flash" and self.reasoning is None:
            # A preceding non-thinking action has no reasoning. Flash still requires
            # the field on tool history when the next request resumes default thinking.
            for message in params["messages"]:
                if (isinstance(message, dict) and message.get("role") == "assistant"
                        and message.get("tool_calls") and message.get("reasoning_content") is None):
                    message["reasoning_content"] = ""
        if self.max_tokens is not None:
            if self.provider_name in {PROVIDER_DEEPSEEK, PROVIDER_QWEN}:
                params["max_tokens"] = self.max_tokens
            else:
                params["max_completion_tokens"] = self.max_tokens
        self._apply_chat_reasoning_params(params)
        return params

    def _build_responses_create_params(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]],
        stream: bool,
        *,
        response_format: Optional[dict] = None,
    ) -> dict:
        params = {
            "model": self.model,
            "input": self._build_responses_input(messages),
            "stream": stream,
            "store": False,
        }

        if isinstance(instructions, list):
            parts = [self._content_to_text(message.get("content")) for message in instructions]
            instruction_text = "\n\n".join(part for part in parts if part)
        else:
            instruction_text = instructions or ""
        if instruction_text:
            params["instructions"] = instruction_text
        if tool_specs:
            params["tools"] = self._function_tools(tool_specs, anthropic=False)
            params["tool_choice"] = "auto"
            params["include"] = ["reasoning.encrypted_content"]
        elif response_format is not None:
            fmt_type = response_format.get("type")
            if fmt_type == "json_schema" and isinstance(response_format.get("json_schema"), dict):
                js = response_format["json_schema"]
                params["text"] = {
                    "format": {
                        "type": "json_schema",
                        "name": js["name"],
                        "schema": js["schema"],
                        "strict": bool(js.get("strict", True)),
                    }
                }
            elif fmt_type == "json_object":
                params["text"] = {"format": {"type": "json_object"}}
        if self.max_tokens is not None:
            params["max_output_tokens"] = self.max_tokens
        if self.reasoning is not None:
            params["reasoning"] = {
                "effort": self.reasoning.effort if self.reasoning.enabled else "none"
            }
        return params

    def _apply_chat_reasoning_params(self, params: dict) -> None:
        reasoning = self.reasoning
        if reasoning is None:
            return
        if self.provider_name == PROVIDER_DEEPSEEK:
            params["extra_body"] = {
                "thinking": {"type": "enabled" if reasoning.enabled else "disabled"}
            }
            if reasoning.enabled:
                params["reasoning_effort"] = reasoning.effort
            return
        if self.provider_name == PROVIDER_QWEN:
            extra_body: dict[str, Any] = {"enable_thinking": reasoning.enabled}
            if reasoning.enabled:
                extra_body["thinking_budget"] = reasoning.budget_tokens
            params["extra_body"] = extra_body
            return
        params["reasoning_effort"] = reasoning.effort if reasoning.enabled else "none"

    @classmethod
    def _build_responses_input(cls, messages: list) -> list:
        input_items = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            message_type = str(message.get("type") or "").strip()
            if message_type in {"reasoning", "function_call", "function_call_output", "message"}:
                input_items.append(cls._to_plain_data(message))
                continue

            role = str(message.get("role") or "").strip()
            if role == "tool":
                input_items.append({
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id") or "call_0"),
                    "output": cls._content_to_text(message.get("content")),
                })
                continue

            if role == "assistant" and message.get("tool_calls"):
                content_text = cls._content_to_text(message.get("content"))
                if content_text:
                    input_items.append({"role": "assistant", "content": content_text})
                for tool_call in message.get("tool_calls") or []:
                    input_items.append(cls._chat_tool_call_to_responses_item(tool_call))
                continue

            if role in {"user", "assistant", "system"}:
                content = cls._message_content(message.get("content"), anthropic=False)
                if content:
                    input_items.append({"role": role, "content": content})
        return input_items

    @classmethod
    def _chat_tool_call_to_responses_item(cls, tool_call: Any) -> dict:
        function = _field(tool_call, "function") or {}
        return {
            "type": "function_call",
            "call_id": _field(tool_call, "id") or _field(tool_call, "call_id") or "call_0",
            "name": _field(function, "name") or _field(tool_call, "name") or "",
            "arguments": _field(function, "arguments") or _field(tool_call, "arguments") or "{}",
        }

    def _build_anthropic_create_params(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]],
        stream: bool,
        *,
        response_format: Optional[dict] = None,
    ) -> dict:
        system, anthropic_messages = self._build_anthropic_messages(
            messages=messages,
            instructions=instructions,
        )
        params = {
            "model": self.model,
            "max_tokens": self.max_tokens or AgentConfig.DEFAULT_MAX_TOKENS,
            "messages": anthropic_messages,
            "stream": stream,
        }
        if system:
            params["system"] = system
        if tool_specs:
            params["tools"] = self._function_tools(tool_specs, anthropic=True)
            params["tool_choice"] = {"type": "auto"}
        if self.reasoning is not None:
            if not self.reasoning.enabled:
                params["thinking"] = {"type": "disabled"}
            elif self.reasoning.effort is not None:
                params["thinking"] = {"type": "adaptive", "display": "omitted"}
                params["output_config"] = {"effort": self.reasoning.effort}
            else:
                params["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": self.reasoning.budget_tokens,
                }
        if (
            not tool_specs
            and response_format is not None
            and response_format.get("type") == "json_schema"
            and isinstance(response_format.get("json_schema"), dict)
            and response_format["json_schema"].get("strict") is True
        ):
            params.setdefault("output_config", {})["format"] = {
                "type": "json_schema",
                "schema": response_format["json_schema"]["schema"],
            }
        return params

    @staticmethod
    def _build_chat_messages(
        messages: list,
        instructions: Optional[Union[str, list[dict]]],
        strip_provider_extras: bool = True,
    ) -> list:
        chat_messages = []
        if isinstance(instructions, list):
            chat_messages.extend(dict(message) for message in instructions)
        elif instructions:
            chat_messages.append({"role": "system", "content": instructions})
        chat_messages.extend(messages)
        chat_messages = ModelClient._coalesce_leading_system_messages(chat_messages)
        return ModelClient._strip_message_names(
            chat_messages,
            strip_provider_extras=strip_provider_extras,
        )

    @classmethod
    def _coalesce_leading_system_messages(cls, messages: list) -> list:
        """Merge consecutive leading system messages into one provider-safe message."""
        index = 0
        system_parts: list[str] = []

        while index < len(messages):
            message = messages[index]
            if not isinstance(message, dict):
                break
            role = str(message.get("role") or "").strip()
            if role != "system":
                break
            content_text = cls._content_to_text(message.get("content"))
            if content_text:
                system_parts.append(content_text)
            index += 1

        if index <= 1:
            return messages

        coalesced: list = []
        if system_parts:
            coalesced.append({
                "role": "system",
                "content": "\n\n".join(system_parts),
            })
        coalesced.extend(messages[index:])
        return coalesced

    @staticmethod
    def _strip_message_names(messages: list, *, strip_provider_extras: bool = True) -> list:
        """Remove top-level Chat message names for provider compatibility."""
        stripped_messages = []
        for message in messages:
            if not isinstance(message, dict):
                stripped_messages.append(message)
                continue
            sanitized = dict(message)
            sanitized.pop("name", None)
            if strip_provider_extras:
                sanitized.pop("content_blocks", None)
            stripped_messages.append(sanitized)
        return stripped_messages

    @classmethod
    def _build_anthropic_messages(
        cls,
        messages: list,
        instructions: Optional[Union[str, list[dict]]],
    ) -> tuple[str, list[dict]]:
        chat_messages = cls._build_chat_messages(
            messages,
            instructions,
            strip_provider_extras=False,
        )
        system_parts: list[str] = []
        anthropic_messages: list[dict] = []

        for message in chat_messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "").strip()
            content = message.get("content")
            if role == "system":
                content_text = cls._content_to_text(content)
                if content_text:
                    system_parts.append(content_text)
                continue
            converted = cls._to_anthropic_message(message)
            if converted is not None:
                anthropic_messages.append(converted)

        return "\n\n".join(system_parts), cls._coalesce_anthropic_messages(anthropic_messages)

    @classmethod
    def _to_anthropic_message(cls, message: dict) -> Optional[dict]:
        role = str(message.get("role") or "").strip()
        if role not in {"user", "assistant", "tool"}:
            return None

        if role == "tool":
            return {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": str(message.get("tool_call_id") or "call_0"),
                    "content": cls._content_to_text(message.get("content")),
                }],
            }

        content_blocks = message.get("content_blocks")
        if role == "assistant" and isinstance(content_blocks, list):
            return {
                "role": "assistant",
                "content": cls._normalize_anthropic_content_blocks(content_blocks),
            }

        tool_calls = message.get("tool_calls") or []
        if role == "assistant" and tool_calls:
            blocks = []
            content_text = cls._content_to_text(message.get("content"))
            if content_text:
                blocks.append({"type": "text", "text": content_text})
            reasoning_content = message.get("reasoning_content")
            if isinstance(reasoning_content, str) and reasoning_content:
                blocks.append({"type": "thinking", "thinking": reasoning_content})
            for tool_call in tool_calls:
                function = _field(tool_call, "function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": _field(tool_call, "id") or "call_0",
                    "name": _field(function, "name") or "",
                    "input": cls._json_loads(_field(function, "arguments") or "{}"),
                })
            return {"role": "assistant", "content": blocks}

        return {
            "role": role,
            "content": cls._message_content(message.get("content"), anthropic=True),
        }

    @classmethod
    def _message_content(cls, content: Any, *, anthropic: bool) -> Union[str, list[dict]]:
        if not isinstance(content, list):
            return cls._content_to_text(content)

        blocks = []
        text_type = "text" if anthropic else "input_text"
        for item in content:
            item_type = _field(item, "type")
            if item_type == "image_url":
                url = _field(_field(item, "image_url"), "url")
                if anthropic:
                    image = cls._to_anthropic_image_block(url)
                    if image:
                        blocks.append(image)
                elif url:
                    blocks.append({"type": "input_image", "image_url": str(url)})
            else:
                text = _field(item, "text") if item_type == "text" else cls._content_to_text(item)
                if text:
                    blocks.append({"type": text_type, "text": str(text)})
        return blocks or ""

    @staticmethod
    def _to_anthropic_image_block(url: Any) -> Optional[dict]:
        if not isinstance(url, str) or not url:
            return None
        if url.startswith("data:image/") and ";base64," in url:
            media_type, data = url[5:].split(";base64,", 1)
            return {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": data,
                },
            }
        if url.startswith(("http://", "https://")):
            return {
                "type": "image",
                "source": {
                    "type": "url",
                    "url": url,
                },
            }
        return None

    @classmethod
    def _coalesce_anthropic_messages(cls, messages: list[dict]) -> list[dict]:
        coalesced: list[dict] = []
        for message in messages:
            if coalesced and coalesced[-1]["role"] == message["role"]:
                coalesced[-1]["content"] = cls._merge_anthropic_content(
                    coalesced[-1]["content"],
                    message["content"],
                )
                continue
            coalesced.append(message)
        return coalesced

    @classmethod
    def _merge_anthropic_content(cls, left: Any, right: Any) -> Union[str, list[dict]]:
        if isinstance(left, str) and isinstance(right, str):
            if not left:
                return right
            if not right:
                return left
            return f"{left}\n\n{right}"
        return [*cls._as_anthropic_blocks(left), *cls._as_anthropic_blocks(right)]

    @staticmethod
    def _as_anthropic_blocks(content: Any) -> list[dict]:
        if isinstance(content, list):
            return content
        if isinstance(content, str) and content:
            return [{"type": "text", "text": content}]
        return []

    @staticmethod
    def _function_tools(tool_specs: list, *, anthropic: bool) -> list[dict]:
        tools = []
        for tool_spec in tool_specs:
            function = _field(tool_spec, "function") or tool_spec
            name = _field(function, "name")
            if not name:
                continue
            tool = {
                "name": name,
                "description": _field(function, "description") or "",
                ("input_schema" if anthropic else "parameters"): _field(function, "parameters") or {"type": "object"},
            }
            if not anthropic:
                tool.update(type="function", strict=bool(_field(function, "strict", False)))
            tools.append(tool)
        return tools

    @classmethod
    def _non_stream_output(cls, response, model_api: str) -> tuple[str, list[ChatToolCall]]:
        text = ""
        try:
            if model_api == MODEL_API_ANTHROPIC_MESSAGES:
                blocks = cls._normalize_anthropic_content_blocks(_field(response, "content") or [])
                text = cls._text_from_anthropic_blocks(blocks)
                calls = cls._anthropic_calls(blocks, blocks, text)
                _check_stop(_field(response, "stop_reason"), bool(calls),
                            text_stops=("end_turn", "stop_sequence"), tool_stop="tool_use")
            elif model_api == MODEL_API_OPENAI_RESPONSES:
                text = cls._extract_responses_text(response)
                calls = cls._completed_responses_calls(response, text)
            else:
                text = cls._extract_response_text(response)
                choice = cls._first_choice(response)
                if _field(_field(choice, "message"), "refusal"):
                    raise _TurnOutputError("refusal", "model_refused")
                calls = cls._extract_tool_calls(response, text)
                _check_stop(_field(choice, "finish_reason"), bool(calls), text_stops=("stop",), tool_stop="tool_calls")
            return text, calls
        except _TurnOutputError as exc:
            exc.partial_text = text
            raise

    @classmethod
    def _completed_responses_calls(cls, response, text: str) -> list[ChatToolCall]:
        items = cls._to_plain_data(_field(response, "output") or [])
        status = _field(response, "status")
        if status != "completed":
            reason = _field(_field(response, "incomplete_details"), "reason") or status
            raise _terminal_error(reason)
        if any(block.get("type") == "refusal" for item in items if item.get("type") == "message"
               for block in item.get("content") or []):
            raise _TurnOutputError("refusal", "model_refused")
        if any(item.get("status") not in (None, "completed") for item in items):
            raise _TurnOutputError("incomplete_output_item")
        for item in items:
            kind = item.get("type") or ""
            if (kind.endswith("_call") and kind != "function_call") or kind == "mcp_approval_request":
                raise _TurnOutputError("unsupported_tool_call", "invalid_tool_call")
        return cls._responses_calls(items, items, text)

    @staticmethod
    def _empty_output_error() -> ModelErrorEvent:
        return ModelErrorEvent(code="empty_model_response", message="No valid output from model response.")

    @classmethod
    def _completed_turn_events(
        cls,
        text: str,
        tool_calls: list[ChatToolCall],
    ) -> list[ModelStreamEvent]:
        events: list[ModelStreamEvent] = []
        if text.strip():
            events.append(ModelStreamEvent(type="text", delta=text))
        if tool_calls:
            events.append(ModelStreamEvent(type="tool_calls", tool_calls=tool_calls))
        if not events:
            events.append(ModelStreamEvent(
                type="error",
                error=cls._empty_output_error(),
            ))
        return events

    @staticmethod
    def _stream_end_events(tool_calls: list[ChatToolCall], text_parts: list[str]):
        if tool_calls:
            yield ModelStreamEvent(type="tool_calls", tool_calls=tool_calls)
            return

        if not any(part.strip() for part in text_parts):
            yield ModelStreamEvent(
                type="error",
                error=ModelErrorEvent(
                    code="empty_stream_response",
                    message="No valid output from model response.",
                ),
            )

    async def _iter_chat_turn_events(self, response) -> AsyncGenerator[ModelStreamEvent, None]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_call_parts: dict[int, dict] = {}

        finish = None
        refused = False
        async for chunk in response:
            provider_usage(_field(chunk, "usage"))
            choice = self._first_choice(chunk)
            if choice is None:  # Final usage chunk, or a different choice.
                continue
            if finish is not None:
                raise _TurnOutputError("choice_after_finish")
            delta = _field(choice, "delta")
            finish = _field(choice, "finish_reason")
            refused |= bool(_field(delta, "refusal"))
            reasoning = _field(delta, "reasoning_content")
            if reasoning:
                reasoning_parts.append(reasoning)
            if _field(delta, "tool_calls"):
                provider_tool_delta()
            self._merge_stream_tool_calls(tool_call_parts, delta)
            content = _field(delta, "content")
            if content:
                text_parts.append(content)
                yield ModelStreamEvent(type="delta", delta=content)

        if refused:
            raise _TurnOutputError("refusal", "model_refused")
        reasoning = "".join(reasoning_parts) or None
        text = "".join(text_parts) or None
        calls = [ChatToolCall.from_raw(tool_call_parts[i], reasoning, text) for i in sorted(tool_call_parts)]
        _check_stop(finish, bool(calls), text_stops=("stop",), tool_stop="tool_calls")
        for event in self._stream_end_events(calls, text_parts):
            yield event

    async def _iter_responses_turn_events(self, response) -> AsyncGenerator[ModelStreamEvent, None]:
        text_parts: list[str] = []
        final_items = {}
        pending_items = set()
        observed_calls = {}
        phases = {}
        refused = False
        async for event in response:
            kind = _field(event, "type")
            provider_usage(_field(_field(event, "response"), "usage"))
            index = _field(event, "output_index")
            if kind == "response.function_call_arguments.delta":
                provider_tool_delta()
            if kind in {"response.output_item.added", "response.output_item.done"}:
                item = _field(event, "item")
                if type(index) is not int or index < 0 or item is None:
                    raise _TurnOutputError("invalid_output_item")
                if _field(item, "type") == "function_call":
                    provider_tool_delta()
                    call_id = _field(item, "call_id")
                    if observed_calls.get(index) and call_id and observed_calls[index] != call_id:
                        raise _TurnOutputError("inconsistent_output_item")
                    observed_calls[index] = call_id or observed_calls.get(index)
                if kind == "response.output_item.added":
                    if _field(item, "type") == "message" and _field(item, "role") == "assistant":
                        phases[index] = _field(item, "phase")
                    pending_items.add(index)
                else:
                    final_items[index] = item
                    pending_items.discard(index)
            elif kind in {"response.refusal.delta", "response.refusal.done"}:
                refused = True
            elif kind in {"response.output_text.delta", "response.text.delta"}:
                delta = _field(event, "delta")
                if delta and phases.get(index) != "commentary":
                    text_parts.append(delta)
                    yield ModelStreamEvent(type="delta", delta=delta, final_answer=(
                        phases.get(index) == "final_answer" and index in pending_items
                        and not observed_calls and not refused
                    ))
            elif kind in {"response.failed", "response.incomplete", "error", "response.completed"}:
                result = _field(event, "response")
                if kind == "response.completed" and result is None:
                    raise _TurnOutputError("missing_completed_response")
                # The complete output array is authoritative. Compatible endpoints
                # may instead send final items individually, keyed by output_index.
                items = _field(result, "output")
                if items is None:
                    if kind == "response.completed" and (pending_items or set(final_items) != set(range(len(final_items)))):
                        raise _TurnOutputError("unfinished_output_item")
                    items = [final_items[i] for i in sorted(final_items)]
                elif kind == "response.completed":
                    for i, call_id in observed_calls.items():
                        item = items[i] if i < len(items) else None
                        if _field(item, "type") != "function_call" or (call_id and call_id != _field(item, "call_id")):
                            raise _TurnOutputError("inconsistent_output_item")
                snapshot = {"status": _field(result, "status", "completed"), "output": items,
                            "output_text": _field(result, "output_text")}
                final_text = self._extract_responses_text(snapshot)
                streamed = "".join(text_parts)
                if final_text and final_text != streamed:
                    if not final_text.startswith(streamed):
                        raise _TurnOutputError("inconsistent_output_text")
                    suffix = final_text[len(streamed):]
                    text_parts.append(suffix)
                    yield ModelStreamEvent(type="delta", delta=suffix)
                if kind != "response.completed":
                    reason = _field(_field(result, "incomplete_details"), "reason")
                    raise _terminal_error(reason or kind.removeprefix("response."))
                if refused:
                    raise _TurnOutputError("refusal", "model_refused")
                calls = self._completed_responses_calls(snapshot, final_text or streamed)
                # The SDK releases HTTP/1.1 connections at EOF or [DONE], one
                # read beyond response.completed. Never retry a valid response
                # because a compatible endpoint stalls or breaks at that point.
                if isinstance(response, AsyncStream) and response.response.http_version == "HTTP/1.1":
                    try:
                        await asyncio.wait_for(anext(response, None), timeout=0.025)
                    except Exception:
                        logger.debug("Responses stream tail unavailable", exc_info=True)
                for end in self._stream_end_events(calls, text_parts):
                    yield end
                return
        raise _TurnOutputError("missing_terminal")

    async def _iter_anthropic_turn_events(self, response) -> AsyncGenerator[ModelStreamEvent, None]:
        text_parts: list[str] = []
        blocks: dict[int, dict] = {}
        open_blocks = set()
        finish = None
        async for event in response:
            kind = _field(event, "type")
            provider_usage(_field(_field(event, "message"), "usage"))
            provider_usage(_field(event, "usage"))
            index = _field(event, "index")
            if finish and kind.startswith("content_block_"):
                raise _TurnOutputError("content_after_finish")
            if kind == "content_block_start":
                if type(index) is not int or index < 0 or index in blocks:
                    raise _TurnOutputError("invalid_block_start")
                open_blocks.add(index)
                if _field(_field(event, "content_block"), "type") == "tool_use":
                    provider_tool_delta()
            elif kind in {"content_block_delta", "content_block_stop"}:
                if index not in open_blocks:
                    raise _TurnOutputError("unexpected_block_event")
                if kind == "content_block_stop":
                    open_blocks.remove(index)
            elif kind == "message_delta":
                reason = _field(_field(event, "delta"), "stop_reason")
                if reason:
                    if finish:
                        raise _TurnOutputError("duplicate_stop_reason")
                    finish = reason
            elif kind == "error":
                raise _terminal_error("error")
            elif kind == "message_stop":
                has_calls = any(block.get("type") == "tool_use" for block in blocks.values())
                _check_stop(finish, has_calls, text_stops=("end_turn", "stop_sequence"), tool_stop="tool_use")
                if open_blocks or set(blocks) != set(range(len(blocks))):
                    raise _TurnOutputError("unfinished_content_block")
                calls = self._finalize_anthropic_stream_tool_calls(blocks, "".join(text_parts) or None)
                for end in self._stream_end_events(calls, text_parts):
                    yield end
                return

            self._merge_anthropic_stream_event(blocks, event)
            content = self._extract_anthropic_stream_text_delta(event)
            if kind == "content_block_start" and _field(blocks[index], "type") == "text":
                content = _field(blocks[index], "text")
            if content:
                text_parts.append(content)
                yield ModelStreamEvent(type="delta", delta=content)
        raise _TurnOutputError("missing_terminal")

    # ---- Static helpers ----

    @classmethod
    def _to_plain_data(cls, value: Any) -> Any:
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            return cls._to_plain_data(model_dump(exclude_unset=True))
        if isinstance(value, dict):
            return {
                key: cls._to_plain_data(item)
                for key, item in value.items()
            }
        if hasattr(value, "__dict__"):
            return {
                key: cls._to_plain_data(item)
                for key, item in vars(value).items()
            }
        if isinstance(value, list):
            return [cls._to_plain_data(item) for item in value]
        return value

    @staticmethod
    def _json_loads(value: Any) -> Any:
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return value if isinstance(value, dict) else {}

    @classmethod
    def _content_to_text(cls, content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts = []
            for item in content:
                item_type = _field(item, "type")
                if item_type == "text":
                    text = _field(item, "text")
                    if text:
                        text_parts.append(str(text))
                elif item_type == "tool_result":
                    text = _field(item, "content")
                    if text:
                        text_parts.append(str(text))
                elif isinstance(item, str):
                    text_parts.append(item)
            return "\n".join(text_parts)
        return str(content)

    @classmethod
    def _normalize_anthropic_content_blocks(cls, content: list) -> list[dict]:
        return [cls._to_plain_data(block) for block in content if _field(block, "type")]

    @classmethod
    def _text_from_anthropic_blocks(cls, content_blocks: list[dict]) -> str:
        text_parts = []
        for block in content_blocks:
            if _field(block, "type") != "text":
                continue
            text = _field(block, "text")
            if text:
                text_parts.append(str(text))
        return "".join(text_parts)

    @staticmethod
    def _first_choice(response) -> Any:
        return next((c for c in _field(response, "choices") or [] if _field(c, "index", 0) == 0), None)

    @staticmethod
    def _extract_tool_calls(response, text: str) -> list[ChatToolCall]:
        """Return normalized function tool calls from a completed chat response."""
        choice = ModelClient._first_choice(response)
        if choice is None:
            return []
        message = _field(choice, "message")
        raw_tool_calls = _field(message, "tool_calls") or []
        reasoning_content = _field(message, "reasoning_content")
        return [
            ChatToolCall.from_raw(
                tool_call,
                reasoning_content=reasoning_content,
                assistant_content=text or None,
            )
            for tool_call in raw_tool_calls
        ]

    @staticmethod
    def _extract_response_text(response, fallback_text: str = "") -> str:
        """Extract assistant message text from a completed chat response."""
        choice = ModelClient._first_choice(response)
        if choice is None:
            return fallback_text

        message = _field(choice, "message")
        content = _field(message, "content")
        if isinstance(content, str) and content:
            return content
        if isinstance(content, list):
            text_parts = []
            for item in content:
                if _field(item, "type") == "text":
                    text = _field(item, "text")
                    if text:
                        text_parts.append(text)
            if text_parts:
                return "".join(text_parts)

        return fallback_text

    @staticmethod
    def _extract_responses_text(response, fallback_text: str = "") -> str:
        """Extract assistant text from a completed Responses API response."""
        items = _field(response, "output", []) or []
        output_text = _field(response, "output_text")
        # The SDK convenience property concatenates commentary and answers.
        if output_text and isinstance(output_text, str) and not any(_field(i, "phase") == "commentary" for i in items):
            return output_text

        text_parts = []
        for output_item in items:
            if _field(output_item, "phase") == "commentary":
                continue
            if _field(output_item, "type") != "message":
                continue
            for content_item in _field(output_item, "content", []) or []:
                text = _field(content_item, "text")
                if isinstance(text, str) and text:
                    text_parts.append(text)
        return "".join(text_parts) or fallback_text

    @staticmethod
    def _responses_calls(items, replay, text) -> list[ChatToolCall]:
        return [
            ChatToolCall.from_responses_item(item, replay, text or None)
            for item in items
            if _field(item, "type") == "function_call"
        ]

    @staticmethod
    def _anthropic_calls(items, replay, text) -> list[ChatToolCall]:
        if any(_field(block, "type") in {"server_tool_use", "mcp_tool_use"} for block in items):
            raise _TurnOutputError("unsupported_tool_call", "invalid_tool_call")
        return [
            ChatToolCall.from_anthropic_block(block, replay, text or None)
            for block in items
            if _field(block, "type") == "tool_use"
        ]

    @staticmethod
    def _merge_stream_tool_calls(tool_call_parts: dict[int, dict], delta) -> None:
        for raw_tool_call in _field(delta, "tool_calls") or []:
            index = _field(raw_tool_call, "index")
            if index is None:
                raise _TurnOutputError("missing_tool_index", "invalid_tool_call")
            part = tool_call_parts.setdefault(
                int(index),
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            call_id = _field(raw_tool_call, "id")
            if call_id:
                if part["id"] and part["id"] != call_id:
                    raise _TurnOutputError("conflicting_tool_id", "invalid_tool_call")
                part["id"] = call_id
            call_type = _field(raw_tool_call, "type")
            if call_type:
                part["type"] = call_type

            function = _field(raw_tool_call, "function") or {}
            name = _field(function, "name")
            if name:
                if part["function"]["name"] and part["function"]["name"] != name:
                    raise _TurnOutputError("conflicting_tool_name", "invalid_tool_call")
                part["function"]["name"] = name
            arguments = _field(function, "arguments")
            if arguments:
                part["function"]["arguments"] += arguments

    @staticmethod
    def _extract_anthropic_stream_text_delta(event) -> str:
        if _field(event, "type") != "content_block_delta":
            return ""
        delta = _field(event, "delta")
        if _field(delta, "type") != "text_delta":
            return ""
        text = _field(delta, "text")
        return text if isinstance(text, str) else ""

    @staticmethod
    def _merge_anthropic_stream_event(content_blocks: dict[int, dict], event) -> None:
        event_type = _field(event, "type")
        index = _field(event, "index")
        if index is None:
            return
        index = int(index)

        if event_type == "content_block_start":
            content_blocks[index] = ModelClient._to_plain_data(_field(event, "content_block"))
            return
        if event_type != "content_block_delta":
            return

        delta = _field(event, "delta")
        block = content_blocks[index]
        # Preserve signed thinking and redacted blocks verbatim for the next request.
        delta_fields = {
            "text_delta": ("text", "text", "text"),
            "thinking_delta": ("thinking", "thinking", "thinking"),
            "signature_delta": ("thinking", "signature", "signature"),
            "input_json_delta": ("tool_use", "input_json", "partial_json"),
        }
        fields = delta_fields.get(_field(delta, "type"))
        if fields:
            block_type, target, source = fields
            if block.get("type") != block_type:
                raise _TurnOutputError("unexpected_block_delta")
            fragment = _field(delta, source)
            if not isinstance(fragment, str):
                raise _TurnOutputError("invalid_block_delta")
            block[target] = block.get(target, "") + fragment
        elif block.get("type") == "tool_use":
            raise _TurnOutputError("unknown_tool_delta", "invalid_tool_call")

    @staticmethod
    def _finalize_anthropic_stream_tool_calls(
        content_blocks: dict[int, dict],
        assistant_content: Optional[str] = None,
    ) -> list[ChatToolCall]:
        normalized_blocks = []
        raw_inputs = []
        for index in sorted(content_blocks):
            block = dict(content_blocks[index])
            if block.get("type") == "tool_use":
                raw = block.pop("input_json", "")
                raw_inputs.append(raw)
                if raw:
                    try:
                        block["input"] = _tool_arguments(raw)
                    except _InvalidArguments:
                        pass  # Validate raw arguments together after checking all identities.
            normalized_blocks.append(block)

        if assistant_content is None:
            assistant_content = ModelClient._text_from_anthropic_blocks(normalized_blocks) or None

        calls = ModelClient._anthropic_calls(normalized_blocks, normalized_blocks, assistant_content)
        for call, raw in zip(calls, raw_inputs):
            if raw:
                call.arguments = raw
        return calls
