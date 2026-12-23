import asyncio
import json
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ...integrations.langfuse import NoopObservabilityRuntime
from ...schemas.attachment import unique_attachments
from ..handlers.model import ChatToolCall
from ..config import AgentConfig
from .manager import ToolManager
from .guards import ToolCallContext, ToolDecision, ToolGuardResult
from ...components import MessageStorage
from ...utils.file_lock import drain_task
from ...utils.image_utils import MAX_SEE_IMAGE_PER_STEP, SUPPORTED_UPLOAD_IMAGE_MIME_TYPES, is_image_output
from ...tools.artifact_tool import (
    artifact_attachment_description,
    artifact_attachments,
    is_artifact_attachment_result,
)
from ...tools.see_image_tool import SEE_IMAGE_TYPE, is_see_image_result, see_image_observation


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolDisplayResult:
    """Displayable output from tool execution."""

    content: str
    description: str
    attachments: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class _ToolSession:
    user_id: str = ""
    channel: Optional[str] = None
    room_name: Optional[str] = None
    inbox_kind: str = ""


class ToolExecutor:
    """Executes tool calls, handles image display results, and manages concurrent execution."""

    def __init__(
        self,
        tool_manager: ToolManager,
        message_storage: MessageStorage,
        client: Any,
        observability: Any = None,
        guards: Optional[list] = None,
        workspace_dir: Optional[Any] = None,
    ):
        self.tool_manager = tool_manager
        self.message_storage = message_storage
        self.client = client
        self.observability = observability
        self.guards = list(guards or [])
        self.workspace_dir = workspace_dir
        self._see_image_already_visible = 0
        self._see_image_paths: list[str] = []
        self._see_image_lock = asyncio.Lock()
        self.active_batches: set[asyncio.Task] = set()

    def begin_see_image_turn(self, already_visible: int = 0) -> None:
        self._see_image_already_visible = max(0, int(already_visible))
        self._see_image_paths = []

    def pending_see_image_paths(self) -> list[str]:
        return list(self._see_image_paths)

    def _queue_see_image_path(self, path: str) -> str | None:
        relative = str(path or "").strip()
        if not relative:
            return "Image path is empty"
        if relative in self._see_image_paths:
            self._see_image_paths.remove(relative)
            self._see_image_paths.append(relative)
            return None
        if len(self._see_image_paths) >= MAX_SEE_IMAGE_PER_STEP:
            return (
                f"Deferred view_image for {relative}: at most {MAX_SEE_IMAGE_PER_STEP} images "
                "can be opened per step."
            )
        self._see_image_paths.append(relative)
        return None

    async def handle_tool_calls(
        self,
        tool_calls: list,
        input_messages: list,
        max_concurrent_tools: int = AgentConfig.DEFAULT_MAX_CONCURRENT_TOOLS,
        *,
        user_id: str = "",
        channel: Optional[str] = None,
        room_name: Optional[str] = None,
        inbox_kind: str = "",
        completed_update_id: Optional[str] = None,
    ) -> Optional[ToolDisplayResult]:
        """
        Handle tool calls by executing them concurrently with concurrency limit.

        Returns:
            None if no displayable output, otherwise a ToolDisplayResult.
        """
        session = _ToolSession(user_id, channel, room_name, inbox_kind)
        if not tool_calls:
            return None

        calls = map(ChatToolCall.for_execution, tool_calls)
        function_calls = [call for call in calls if call.name]
        if not function_calls:
            return None

        replay = next((call.response_items for call in function_calls if call.response_items), None)
        if replay:
            input_messages.extend(dict(item) for item in replay)
        else:
            first = function_calls[0]
            content = first.assistant_content
            assistant_message = {
                "role": "assistant",
                "content": content if isinstance(content, str) and content else None,
                "tool_calls": [call.as_chat_function() for call in function_calls],
            }
            if first.reasoning_content is not None:
                assistant_message["reasoning_content"] = first.reasoning_content
            if first.content_blocks is not None:
                assistant_message["content_blocks"] = first.content_blocks
            input_messages.append(assistant_message)

        self._see_image_paths = []
        semaphore = asyncio.Semaphore(max_concurrent_tools)
        owner = asyncio.current_task()
        initial_cancels = owner.cancelling()
        failed = False

        def stopped():
            # Shielding the join lets a child be scheduled before its cancelled
            # parent resumes. Check the cancellation request at dispatch too.
            return failed or owner.cancelling() > initial_cancels

        async def execute_with_semaphore(tool_call):
            nonlocal failed
            # Preserve the provider's complete call batch and result ordering.
            # The agent has already emitted this message before tool dispatch.
            if tool_call.call_id == completed_update_id and tool_call.name == "send_update":
                return self._tool_result_message(tool_call.call_id, "Update issued to the current conversation."), None
            image_lock = self._see_image_lock if tool_call.name == "view_image" else nullcontext()
            async with semaphore, image_lock:
                # Closing admission here prevents a newly unblocked waiter from
                # starting another operation before the parent observes failure.
                if stopped():
                    return
                try:
                    return await asyncio.wait_for(
                        self.execute_single(tool_call, session=session, stopped=stopped),
                        timeout=AgentConfig.TOOL_CALL_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    call = ChatToolCall.for_execution(tool_call)
                    logger.warning(
                        "Tool timed out name=%s call_id=%s timeout=%ss",
                        call.name, call.call_id, AgentConfig.TOOL_CALL_TIMEOUT_SECONDS,
                    )
                    return self._tool_result_message(
                        call.call_id,
                        f"Tool `{call.name}` timed out after {AgentConfig.TOOL_CALL_TIMEOUT_SECONDS:g}s.",
                    ), None
                except BaseException:
                    failed = True
                    raise

        tasks = [asyncio.create_task(execute_with_semaphore(tc)) for tc in function_calls]
        batch = asyncio.gather(*tasks)
        self.active_batches.add(owner)
        try:
            results = await asyncio.shield(batch)
        except BaseException:
            failed = True
            for task in tasks:
                task.cancel()
            # Join even through repeated caller cancellation. Keep the original
            # exception type used by turn and scheduled-task error handling.
            await drain_task(asyncio.gather(batch, *tasks, return_exceptions=True))
            raise
        finally:
            self.active_batches.discard(owner)

        pending_contents = []
        pending_descriptions = []
        pending_attachments = []

        for tool_message, display_result in results:
            input_messages.append(
                self._to_responses_tool_result(tool_message)
                if replay
                else tool_message
            )
            if display_result is None:
                continue
            if display_result.content:
                pending_contents.append(display_result.content)
            if display_result.description:
                pending_descriptions.append(display_result.description)
            pending_attachments.extend(display_result.attachments)

        if pending_contents or pending_attachments:
            return ToolDisplayResult(
                content="\n\n".join(pending_contents),
                description="\n\n".join(pending_descriptions),
                attachments=unique_attachments(pending_attachments),
            )

        return None

    async def execute_single(
        self,
        tool_call,
        *,
        session: _ToolSession = _ToolSession(),
        stopped: Optional[Callable[[], bool]] = None,
    ) -> tuple[dict, Optional[ToolDisplayResult]]:
        """Execute a single tool call and return (tool_message, display_result)."""
        call = ChatToolCall.for_execution(tool_call)
        name, call_id = call.name, call.call_id
        try:
            args = json.loads(call.arguments or "{}")
        except Exception as e:
            logger.error("Tool args parse error: %s", e)
            return self._tool_result_message(call_id, f"Tool args parse error: {e}"), None

        if not isinstance(args, dict):
            return self._tool_result_message(call_id, "Tool args must be a JSON object."), None

        func = self.tool_manager.get_tool(name)
        if not func:
            return self._tool_result_message(call_id, f"Tool `{name}` not found."), None

        call_ctx = ToolCallContext(
            name=name,
            args=args,
            workspace_dir=self.workspace_dir,
            user_id=session.user_id,
            channel=session.channel,
            room_name=session.room_name,
            inbox_kind=session.inbox_kind,
        )
        denied = await self._pre_execute(call_ctx)
        if denied is not None:
            return self._tool_result_message(call_id, denied), None

        if stopped is not None and stopped():
            return self._tool_result_message(call_id, "Tool batch stopped"), None
        from ..runtime.task_receipts import record_task_tool
        await record_task_tool(name, getattr(func, "retry_safety", "external"))
        if stopped is not None and stopped():
            return self._tool_result_message(call_id, "Tool batch stopped"), None
        logger.info("Calling tool: %s", name)

        observe = getattr(self.observability, "tool_call", None)
        if not callable(observe):
            observe = NoopObservabilityRuntime().tool_call
        with observe(name=name, call_id=call_id, arguments=args) as tool_obs:
            try:
                result = await func(**args)
                result = await self._post_execute(call_ctx, result)
                # Guards and direct callers see the original result. Tools may
                # omit editor-only metadata from the model's context.
                render = getattr(func, "model_result", None)
                if callable(render) and not asyncio.iscoroutinefunction(render):
                    result = render(result)
            except Exception as e:
                logger.error("Tool %s failed: %s", name, type(e).__name__)
                result = f"Tool error: {e}"
                tool_obs.set_error(str(e))

            display = None
            if (name == "device" and args.get("action") == "call" and args.get("capability") == "shell"
                    and isinstance(result, dict) and result.get("status") == "success"
                    and args.get("device_id") == result.get("device_id")):
                for attachment in result.get("attachments", []):
                    if attachment.get("mime_type") in SUPPORTED_UPLOAD_IMAGE_MIME_TYPES:
                        notice = self._queue_see_image_path(attachment.get("path", ""))
                        if notice:
                            result.setdefault("vision_warnings", []).append(notice)
            if is_see_image_result(result):
                notice = self._queue_see_image_path(str(result.get("path") or ""))
                preview = output = notice or see_image_observation(result)
            elif isinstance(result, dict) and result.get("type") == SEE_IMAGE_TYPE and result.get("status") == "error":
                preview = output = str(result.get("message") or "view_image failed")
            else:
                preview = output = (
                    json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                    if isinstance(result, (dict, list)) else str(result)
                )
                if is_artifact_attachment_result(result):
                    if session.inbox_kind == "subconscious_turn":
                        output = "File staged. Delivery requires a final speak decision to an API or Weixin recipient."
                    else:
                        output = artifact_attachment_description(name, result)
                    display = ToolDisplayResult("", output, artifact_attachments(result))
                elif is_image_output(preview):
                    output = self._image_result_description(name, args.get("prompt", ""))
                    display = ToolDisplayResult(preview, output)

            logger.info("Tool %s completed, output_chars=%d", name, len(output))
            tool_obs.set_output(output)
            return self._tool_result_message(call_id, output), display

    async def _pre_execute(self, ctx: ToolCallContext) -> Optional[str]:
        for guard in self.guards:
            pre_execute = getattr(guard, "pre_execute", None)
            if not callable(pre_execute):
                continue
            outcome = await pre_execute(ctx)
            if not isinstance(outcome, ToolGuardResult):
                continue
            if outcome.decision is ToolDecision.ALLOW:
                continue
            reason = outcome.reason or "tool call denied"
            if outcome.decision is ToolDecision.ASK:
                reason = f"approval required: {reason}"
            return f"Tool error: {reason}"
        return None

    async def _post_execute(self, ctx: ToolCallContext, result: Any) -> Any:
        current = result
        for guard in self.guards:
            post_execute = getattr(guard, "post_execute", None)
            if not callable(post_execute):
                continue
            current = await post_execute(ctx, current)
        return current

    @staticmethod
    def _image_result_description(tool_name: str, prompt_hint: Any = "") -> str:
        description = f"[Image returned by tool `{tool_name}` and displayed to user."
        prompt = str(prompt_hint or "").strip()
        if prompt:
            description += f" Prompt: {prompt}."
        return description + "]"

    @staticmethod
    def _tool_result_message(call_id: str, content: str) -> dict:
        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": content,
        }

    @staticmethod
    def _to_responses_tool_result(tool_message: dict) -> dict:
        return {
            "type": "function_call_output",
            "call_id": tool_message.get("tool_call_id") or "call_0",
            "output": tool_message.get("content") or "",
        }
