import asyncio
import copy
import inspect
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Optional, Union

import httpx
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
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
            arguments=_field(function, "arguments") or "{}",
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
        input_value = _field(raw_tool_block, "input") or {}
        return cls(
            call_id=_field(raw_tool_block, "id") or "",
            name=_field(raw_tool_block, "name") or "",
            arguments=ModelClient._json_dumps(input_value),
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
            call_id=_field(raw_tool_call, "call_id") or _field(raw_tool_call, "id") or "",
            name=_field(raw_tool_call, "name") or "",
            arguments=_field(raw_tool_call, "arguments") or "{}",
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


class _EmptyModelResponseError(RuntimeError):
    """A parsed response had no visible answer or supported tool call."""

    def __init__(self, details: dict, *, retryable: bool):
        super().__init__(f"No valid output from model response (finish_reason={details['finish_reason']}).")
        self.details = details
        self.retryable = retryable


def _model_error_event(exc: BaseException, *, stream: bool = False) -> ModelErrorEvent:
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
        # SDK copies share the transport and preserve tracing wrappers. Feature
        # clients (search/images) retain their own independent request policies.
        self.client = (
            client.with_options(
                max_retries=0,
                timeout=httpx.Timeout(self.request_timeout, connect=min(5.0, self.request_timeout)),
            )
            if isinstance(client, (AsyncOpenAI, AsyncAnthropic))
            else client
        )
        self.model = model
        self.provider_name = normalize_provider_name(provider_name) or PROVIDER_OPENAI
        self.model_api = normalize_provider_model_api(model_api or MODEL_API_OPENAI_CHAT_COMPLETIONS)
        if self.model_api == MODEL_API_OPENAI_CHAT_COMPLETIONS and isinstance(self.client, AsyncOpenAI):
            # The SDK imports its resources lazily. Do this at agent startup,
            # before the first message is waiting. No request is sent here.
            _ = self.client.chat.completions
        self.max_tokens = default_model_max_tokens(self.provider_name) if max_tokens is None else max_tokens
        self.reasoning = reasoning

    async def call(
        self,
        messages: list,
        tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]] = None,
        *,
        response_format: Optional[dict] = None,
    ) -> tuple[ReplyType, object]:
        """
        Call the AI model with prepared messages.

        Args:
            messages: Input message list (user/assistant/tool content only).
            tool_specs: Tool specifications for the model.
            instructions: Static behavioural instructions (system prompt).
            response_format: Optional structured output schema/format specification.
        Returns:
            Tuple of (ReplyType, response_object).
        """
        try:
            text, calls = await self._request_output(
                messages,
                tool_specs,
                instructions=instructions,
                response_format=response_format,
            )
            if calls:
                return ReplyType.TOOL_CALL, calls
            if text:
                return ReplyType.SIMPLE_REPLY, text
            logger.warning("%s response contains no valid output", self.model_api)
            return ReplyType.ERROR, self._empty_output_error()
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
    def _is_unsupported_response_format_error(exc: BaseException) -> bool:
        status = getattr(exc, "status_code", None)
        if status is not None and status != 400:
            return False
        detail = str(exc).lower()
        return any(
            token in detail
            for token in ("response_format", "json_schema", "output_config", "text.format")
        )

    async def _create_response(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]], *, stream: bool,
        response_format: Optional[dict] = None,
    ):
        async def _send(fmt: Optional[dict]):
            if self.model_api == MODEL_API_ANTHROPIC_MESSAGES:
                return await self.client.messages.create(
                    **self._build_anthropic_create_params(messages, tool_specs, instructions, stream, response_format=fmt)
                )
            if self.model_api == MODEL_API_OPENAI_RESPONSES:
                return await self.client.responses.create(
                    **self._build_responses_create_params(messages, tool_specs, instructions, stream, response_format=fmt)
                )
            return await self.client.chat.completions.create(
                **self._build_create_params(messages, tool_specs, instructions, stream, response_format=fmt)
            )

        try:
            return await _send(response_format)
        except Exception as exc:
            if response_format is not None and self._is_unsupported_response_format_error(exc):
                logger.debug("Provider rejected response_format; retrying without it: %s", exc)
                return await _send(None)
            raise

    async def _request_output(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]] = None,
        *,
        response_format: Optional[dict] = None,
    ):
        empty_retries = 0
        async for attempt in self._retries():
            with attempt:
                response = await asyncio.wait_for(
                    self._create_response(
                        messages, tool_specs, instructions, stream=False, response_format=response_format,
                    ),
                    timeout=self.request_timeout,
                )
                text, calls = self._non_stream_output(response, self.model_api)
                if self.model_api == MODEL_API_OPENAI_CHAT_COMPLETIONS and not (text.strip() or calls):
                    error = self._empty_chat_response_error(response, text, attempt.retry_state.attempt_number)
                    if error.retryable and error.details["finish_reason"] != "insufficient_system_resource":
                        error.retryable = empty_retries == 0
                        empty_retries += 1
                    raise error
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

    async def _stream_response_once(
        self, messages: list, tool_specs: Optional[list],
        instructions: Optional[Union[str, list[dict]]],
        *,
        response_format: Optional[dict] = None,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        response = None
        events = None
        deadline = time.monotonic() + self.request_timeout
        try:
            response = await asyncio.wait_for(
                self._create_response(
                    messages, tool_specs, instructions, stream=True, response_format=response_format,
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
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        """Emit one model turn; retry streams only before any event is exposed.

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
                )
                for event in client._completed_turn_events(text, calls):
                    yield event
                return

            async for attempt in client._retries(lambda: not emitted):
                with attempt:
                    events = client._stream_response_once(
                        messages, tool_specs, instructions, response_format=response_format,
                    )
                    try:
                        async for event in events:
                            emitted = True
                            yield event
                    finally:
                        await events.aclose()
        except Exception as exc:
            logger.exception("Model %s failed: %s", "stream" if stream else "call", exc)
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
            "messages": self._build_chat_messages(messages, instructions),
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
        if model_api == MODEL_API_ANTHROPIC_MESSAGES:
            content = _field(response, "content") or []
            blocks = cls._normalize_anthropic_content_blocks(content)
            text = cls._text_from_anthropic_blocks(blocks)
            return text, cls._anthropic_calls(content, blocks, text)
        if model_api == MODEL_API_OPENAI_RESPONSES:
            text = cls._extract_responses_text(response)
            items = _field(response, "output") or []
            return text, cls._responses_calls(items, cls._to_plain_data(items), text)
        text = cls._extract_response_text(response)
        return text, cls._extract_tool_calls(response, text)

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
        if text:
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

        if not text_parts:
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

        async for chunk in response:
            reasoning_delta = self._chat_delta(chunk, "reasoning_content")
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)

            self._merge_stream_tool_calls(tool_call_parts, chunk)

            content = self._chat_delta(chunk, "content")
            if content:
                text_parts.append(content)
                yield ModelStreamEvent(type="delta", delta=content)

        reasoning_content = "".join(reasoning_parts) if reasoning_parts else None
        assistant_content = "".join(text_parts) or None
        tool_calls = self._finalize_stream_tool_calls(
            tool_call_parts,
            reasoning_content=reasoning_content,
            assistant_content=assistant_content,
        )
        for event in self._stream_end_events(tool_calls, text_parts):
            yield event

    async def _iter_responses_turn_events(self, response) -> AsyncGenerator[ModelStreamEvent, None]:
        text_parts: list[str] = []
        tool_call_parts: dict[int, dict] = {}
        response_items: list[dict] = []
        completed_response = None

        async for event in response:
            completed_response = self._merge_responses_stream_event(
                tool_call_parts,
                response_items,
                event,
            ) or completed_response

            content = self._extract_responses_stream_text_delta(event)
            if content:
                text_parts.append(content)
                yield ModelStreamEvent(type="delta", delta=content)

        assistant_content = "".join(text_parts) or None
        tool_calls = self._finalize_responses_stream_tool_calls(
            tool_call_parts,
            response_items,
            assistant_content=assistant_content,
        )
        if not tool_calls and completed_response is not None:
            text, tool_calls = self._non_stream_output(completed_response, MODEL_API_OPENAI_RESPONSES)
            if assistant_content:
                self._set_tool_calls_assistant_content(tool_calls, assistant_content)
            if not tool_calls and not text_parts and text:
                yield ModelStreamEvent(type="delta", delta=text)
                return

        for event in self._stream_end_events(tool_calls, text_parts):
            yield event

    async def _iter_anthropic_turn_events(self, response) -> AsyncGenerator[ModelStreamEvent, None]:
        text_parts: list[str] = []
        content_blocks: dict[int, dict] = {}

        async for event in response:
            self._merge_anthropic_stream_event(content_blocks, event)
            content = self._extract_anthropic_stream_text_delta(event)
            if content:
                text_parts.append(content)
                yield ModelStreamEvent(type="delta", delta=content)

        assistant_content = "".join(text_parts) or None
        tool_calls = self._finalize_anthropic_stream_tool_calls(
            content_blocks,
            assistant_content=assistant_content,
        )
        for event in self._stream_end_events(tool_calls, text_parts):
            yield event

    # ---- Static helpers ----

    @classmethod
    def _to_plain_data(cls, value: Any) -> Any:
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            return cls._to_plain_data(model_dump(exclude_none=True))
        if isinstance(value, dict):
            return {
                key: cls._to_plain_data(item)
                for key, item in value.items()
                if item is not None
            }
        if hasattr(value, "__dict__"):
            return {
                key: cls._to_plain_data(item)
                for key, item in vars(value).items()
                if item is not None
            }
        if isinstance(value, list):
            return [cls._to_plain_data(item) for item in value if item is not None]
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

    @staticmethod
    def _json_dumps(value: Any) -> str:
        try:
            return json.dumps(value if value is not None else {}, ensure_ascii=False)
        except TypeError:
            return json.dumps(str(value), ensure_ascii=False)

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
        blocks = []
        for block in content:
            block_type = _field(block, "type")
            if not block_type:
                continue
            if block_type == "text":
                text = _field(block, "text")
                if text:
                    blocks.append({"type": "text", "text": str(text)})
                continue
            if block_type == "thinking":
                thinking = _field(block, "thinking")
                signature = _field(block, "signature")
                normalized = {
                    "type": "thinking",
                    "thinking": str(thinking) if thinking is not None else "",
                }
                if signature:
                    normalized["signature"] = signature
                blocks.append(normalized)
                continue
            if block_type == "redacted_thinking":
                normalized = cls._to_plain_data(block)
                if isinstance(normalized, dict):
                    blocks.append(normalized)
                continue
            if block_type == "tool_use":
                blocks.append({
                    "type": "tool_use",
                    "id": _field(block, "id") or "call_0",
                    "name": _field(block, "name") or "",
                    "input": _field(block, "input") or {},
                })
                continue
            if isinstance(block, dict):
                blocks.append(dict(block))
        return blocks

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
    def _set_tool_calls_assistant_content(
        tool_calls: list[ChatToolCall],
        assistant_content: Optional[str],
    ) -> None:
        if not assistant_content:
            return
        for tool_call in tool_calls:
            tool_call.assistant_content = assistant_content

    @staticmethod
    def _first_choice(response) -> Any:
        choices = _field(response, "choices") or []
        return choices[0] if choices else None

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
            if _field(tool_call, "type") in (None, "function")
        ]

    @staticmethod
    def _chunk_choices(chunk) -> list:
        return _field(chunk, "choices") or []

    @classmethod
    def _chat_delta(cls, chunk, field: str) -> str:
        for choice in cls._chunk_choices(chunk):
            content = _field(_field(choice, "delta"), field)
            if isinstance(content, str) and content:
                return content
        return ""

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
        output_text = _field(response, "output_text")
        if isinstance(output_text, str) and output_text:
            return output_text

        text_parts = []
        for output_item in _field(response, "output", []) or []:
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
            if _field(item, "type") == "function_call" and _field(item, "name")
        ]

    @staticmethod
    def _anthropic_calls(items, replay, text) -> list[ChatToolCall]:
        return [
            ChatToolCall.from_anthropic_block(block, replay, text or None)
            for block in items
            if _field(block, "type") == "tool_use" and _field(block, "name")
        ]

    @staticmethod
    def _merge_stream_tool_calls(tool_call_parts: dict[int, dict], chunk) -> None:
        for choice in ModelClient._chunk_choices(chunk):
            delta = _field(choice, "delta")
            for raw_tool_call in _field(delta, "tool_calls") or []:
                index = _field(raw_tool_call, "index")
                if index is None:
                    index = len(tool_call_parts)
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
                    part["id"] = call_id
                call_type = _field(raw_tool_call, "type")
                if call_type:
                    part["type"] = call_type

                function = _field(raw_tool_call, "function") or {}
                name = _field(function, "name")
                if name:
                    part["function"]["name"] = name
                arguments = _field(function, "arguments")
                if arguments:
                    part["function"]["arguments"] += arguments

    @staticmethod
    def _finalize_stream_tool_calls(
        tool_call_parts: dict[int, dict],
        reasoning_content: Optional[str] = None,
        assistant_content: Optional[str] = None,
    ) -> list[ChatToolCall]:
        tool_calls = []
        for index in sorted(tool_call_parts):
            part = tool_call_parts[index]
            if not part["id"]:
                part["id"] = f"call_{index}"
            tool_call = ChatToolCall.from_raw(
                part,
                reasoning_content=reasoning_content,
                assistant_content=assistant_content,
            )
            if tool_call.name:
                tool_calls.append(tool_call)
        return tool_calls

    @staticmethod
    def _extract_responses_stream_text_delta(event) -> str:
        event_type = _field(event, "type")
        if event_type not in {"response.output_text.delta", "response.text.delta"}:
            return ""
        delta = _field(event, "delta")
        return delta if isinstance(delta, str) else ""

    @classmethod
    def _merge_responses_stream_event(
        cls,
        tool_call_parts: dict[int, dict],
        response_items: list[dict],
        event,
    ) -> Any:
        event_type = _field(event, "type")
        if event_type == "response.completed":
            return _field(event, "response")

        if event_type == "response.output_item.added":
            raw_item = _field(event, "item") or {}
            item = cls._to_plain_data(raw_item)
            if item:
                response_items.append(item)
            if _field(raw_item, "type") == "function_call":
                index = _field(event, "output_index")
                if index is None:
                    index = len(tool_call_parts)
                part = tool_call_parts.setdefault(int(index), cls._empty_responses_tool_part())
                cls._merge_responses_tool_item(part, raw_item)
            return None

        if event_type == "response.function_call_arguments.delta":
            index = _field(event, "output_index")
            if index is None:
                index = len(tool_call_parts)
            part = tool_call_parts.setdefault(int(index), cls._empty_responses_tool_part())
            item_id = _field(event, "item_id")
            if item_id:
                part["id"] = item_id
            delta = _field(event, "delta")
            if isinstance(delta, str):
                part["arguments"] += delta
            return None

        if event_type == "response.function_call_arguments.done":
            index = _field(event, "output_index")
            if index is None:
                index = len(tool_call_parts)
            part = tool_call_parts.setdefault(int(index), cls._empty_responses_tool_part())
            raw_item = _field(event, "item")
            if raw_item is not None:
                cls._merge_responses_tool_item(part, raw_item, replace_arguments=True)
                return None
            arguments = _field(event, "arguments")
            if isinstance(arguments, str):
                part["arguments"] = arguments
            return None

        return None

    @staticmethod
    def _empty_responses_tool_part() -> dict:
        return {
            "id": "",
            "type": "function_call",
            "call_id": "",
            "name": "",
            "arguments": "",
        }

    @classmethod
    def _merge_responses_tool_item(
        cls,
        part: dict,
        raw_item: Any,
        *,
        replace_arguments: bool = False,
    ) -> None:
        item_id = _field(raw_item, "id")
        if item_id:
            part["id"] = item_id
        call_id = _field(raw_item, "call_id")
        if call_id:
            part["call_id"] = call_id
        name = _field(raw_item, "name")
        if name:
            part["name"] = name
        arguments = _field(raw_item, "arguments")
        if isinstance(arguments, str):
            if replace_arguments:
                part["arguments"] = arguments
            else:
                part["arguments"] += arguments

    @classmethod
    def _finalize_responses_stream_tool_calls(
        cls,
        tool_call_parts: dict[int, dict],
        response_items: list[dict],
        assistant_content: Optional[str] = None,
    ) -> list[ChatToolCall]:
        function_items = []
        for index in sorted(tool_call_parts):
            part = dict(tool_call_parts[index])
            if not part.get("call_id"):
                part["call_id"] = part.get("id") or f"call_{index}"
            if not part.get("arguments"):
                part["arguments"] = "{}"
            function_items.append(part)

        replay_items = [item for item in response_items if item.get("type") != "function_call"]
        if assistant_content and not cls._response_items_have_message_text(replay_items):
            replay_items.append({
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": assistant_content}],
            })
        replay_items.extend(function_items)
        return cls._responses_calls(function_items, replay_items, assistant_content)

    @classmethod
    def _response_items_have_message_text(cls, response_items: list[dict]) -> bool:
        for item in response_items:
            if _field(item, "type") != "message":
                continue
            for content_item in _field(item, "content", []) or []:
                if _field(content_item, "text"):
                    return True
        return False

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
            raw_block = _field(event, "content_block")
            block_type = _field(raw_block, "type")
            if block_type == "text":
                content_blocks[index] = {"type": "text", "text": _field(raw_block, "text") or ""}
            elif block_type == "thinking":
                content_blocks[index] = {
                    "type": "thinking",
                    "thinking": _field(raw_block, "thinking") or "",
                }
                signature = _field(raw_block, "signature")
                if signature:
                    content_blocks[index]["signature"] = signature
            elif block_type == "redacted_thinking":
                normalized = ModelClient._to_plain_data(raw_block)
                if isinstance(normalized, dict):
                    content_blocks[index] = normalized
            elif block_type == "tool_use":
                content_blocks[index] = {
                    "type": "tool_use",
                    "id": _field(raw_block, "id") or f"call_{index}",
                    "name": _field(raw_block, "name") or "",
                    "input_json": "",
                }
            return

        if event_type != "content_block_delta":
            return

        delta = _field(event, "delta")
        delta_type = _field(delta, "type")
        block = content_blocks.setdefault(index, {"type": "text", "text": ""})
        if delta_type == "text_delta":
            block["type"] = "text"
            block["text"] = str(block.get("text") or "") + (_field(delta, "text") or "")
        elif delta_type == "thinking_delta":
            block["type"] = "thinking"
            block["thinking"] = str(block.get("thinking") or "") + (_field(delta, "thinking") or "")
        elif delta_type == "signature_delta":
            block["signature"] = _field(delta, "signature") or ""
        elif delta_type == "input_json_delta":
            block["type"] = "tool_use"
            block["input_json"] = str(block.get("input_json") or "") + (
                _field(delta, "partial_json") or ""
            )

    @staticmethod
    def _finalize_anthropic_stream_tool_calls(
        content_blocks: dict[int, dict],
        assistant_content: Optional[str] = None,
    ) -> list[ChatToolCall]:
        normalized_blocks = []
        for index in sorted(content_blocks):
            block = dict(content_blocks[index])
            if block.get("type") == "tool_use":
                block["input"] = ModelClient._json_loads(block.pop("input_json", "") or "{}")
            normalized_blocks.append(block)

        if assistant_content is None:
            assistant_content = ModelClient._text_from_anthropic_blocks(normalized_blocks) or None

        return ModelClient._anthropic_calls(normalized_blocks, normalized_blocks, assistant_content)
