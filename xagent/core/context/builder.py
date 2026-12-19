"""Build a single initial prompt, without owning Agent or writing memory."""
import asyncio
from dataclasses import dataclass
from typing import Callable, Any
from pathlib import Path
from time import perf_counter

from .audience import memory_scope
from .budget import Budget, ContextOverflow, estimate, fit
from .sharing import MEMORY_TOOLS, eligible
from ...schemas import RoleType
from .diagnostics import TurnClock, record
from .retrieval import recall
from .room import render_room_profile, room_key, room_profile

from ..config import AgentConfig
from ..handlers.message import MessageHandler
from ..experience import storage_cursor
from ..inbox import is_scheduled_work
from ..tooling.manager import ToolManager
from ..working_context import WorkingContextView
from .models import ContextRequest


@dataclass
class ContextBuilder:
    notebook_context_for_turn: Callable
    relationship_context_for_turn: Callable
    skills_catalog_context: Callable
    working_context_for_turn: Callable
    workspace_context: Callable
    memory_handler: Any
    recent_messages: int
    supports_vision: bool
    tool_manager: ToolManager
    workspace_dir: Path | None
    output_tokens: int
    control_specs: tuple[dict, ...]
    clock: TurnClock | None = None

    async def build(self, request: ContextRequest):
        start = perf_counter()
        msg_handler = request.handler
        user_msg = request.message
        user_id = request.user_id
        channel_instructions = request.channel_instructions

        storage = msg_handler.message_storage
        relationships_store = getattr(self.memory_handler, "relationship_store", None)

        async def diary():
            if user_msg.role == RoleType.USER and not eligible(user_msg):
                return ""
            return await self.memory_handler.get_recent_context()

        async def notebook():
            with memory_scope(user_msg, storage, relationships_store):
                return await self.notebook_context_for_turn(user_msg)

        async def history_context():
            # Read coverage before history so the snapshot cannot cover newer
            # messages than the history used to build this turn.
            view = await self.working_context_for_turn()
            boundary = storage_cursor(user_msg.metadata)
            # A summary is lossy. Never let its inclusive coverage own the
            # current request, even if a refresh finished while it was queued.
            if (boundary is not None and view.covers_through_cursor >= boundary) or (
                boundary is None and (request.resumed or is_scheduled_work(user_msg.metadata))
            ):
                view = WorkingContextView()
            recent = await msg_handler.get_recent_messages(
                limit=AgentConfig.history_fetch_depth(self.recent_messages), current_message=user_msg,
                resumed=request.resumed,
            )
            recent = MessageHandler.with_current_input(recent, user_msg)
            with memory_scope(user_msg, storage, relationships_store, report=request.metrics):
                relationships = await self.relationship_context_for_turn() if user_msg.sender_id == user_id else ""
            return view, recent, relationships

        if user_msg.room_name:
            working_context = WorkingContextView()
            recent_messages = [user_msg]
            memory_context = notebook_context = ""
            profile = (await room_profile(user_msg, relationships_store, storage=storage,
                                          notes=getattr(self.memory_handler, "note_store", None))
                       if user_msg.sender_id == user_id else {})
            relationship_context = render_room_profile(profile)
            if request.metrics is not None:
                request.metrics["room_card"] = bool(profile)
            skills_catalog = await asyncio.to_thread(self.skills_catalog_context)
        else:
            reads = [
                asyncio.create_task(history_context()),
                asyncio.create_task(diary()),
                asyncio.create_task(notebook()),
                asyncio.create_task(asyncio.to_thread(self.skills_catalog_context)),
            ]
            try:
                history, memory_context, notebook_context, skills_catalog = await asyncio.gather(*reads)
            except BaseException:
                for read in reads:
                    read.cancel()
                await asyncio.gather(*reads, return_exceptions=True)
                raise
            working_context, recent_messages, relationship_context = history
        tool_names = self.tool_manager.select_tool_names(channel=user_msg.channel)
        tool_specs = self.tool_manager.select_tool_specs(channel=user_msg.channel)
        if user_msg.room_name:
            allowed = MEMORY_TOOLS if user_msg.sender_id == user_id and room_key(user_msg) else set()
            hidden = MEMORY_TOOLS - allowed
            tool_names = [name for name in tool_names if name not in hidden]
            tool_specs = [spec for spec in tool_specs or []
                          if ToolManager._tool_spec_name(spec) not in hidden] or None
        workspace_context = self.workspace_context(tool_names)
        instructions = msg_handler.build_instruction_messages(
            tool_names=tool_names,
            skills_catalog=skills_catalog,
            supports_vision=self.supports_vision,
            workspace_context=workspace_context,
        )

        def render(history, **parts):
            recalled = parts.pop("recalled", "")
            if recalled:
                parts["memory_context"] = (parts["memory_context"] + "\n" + recalled).strip()
            if working_context.summary and not parts["working_summary"]:
                coverage = 0
            else:
                coverage = working_context.covers_through_cursor
            return msg_handler.build_turn_context_messages(
                history, **parts,
                current_user_id=user_id,
                max_messages=self.recent_messages,
                include_images=self.supports_vision,
                workspace_dir=self.workspace_dir,
                current_message=user_msg,
                channel_instructions=channel_instructions,
                covers_through_cursor=coverage,
                prompt_registry=getattr(msg_handler, "prompt_registry", None),
            )

        layers = dict(memory_context=memory_context, relationship_context=relationship_context,
                      notebook_context=notebook_context, working_summary=working_context.summary)
        # Use the renderer’s cursor coverage and safety cap, not the prefetch depth.
        transcript, _ = MessageHandler._budget_transcript_entries(
            MessageHandler.filter_conversation_messages(recent_messages),
            self.recent_messages, working_context.covers_through_cursor,
        )
        layers["recalled"], stats = await recall(
            request, [row for row, _ in transcript], relationships_store,
            handler=self.memory_handler, existing="\n".join(str(v or "") for v in layers.values()),
        )
        available = Budget.configured().available(
            [instructions, tool_specs, *self.control_specs], self.output_tokens)
        if self.clock:
            # Reserve space before fitting history. Refresh the snapshot at dispatch.
            available -= estimate([{"role": "system", "content": self.clock.snapshot()}]) + 1
        try:
            iteration_messages, metrics = fit(render, recent_messages, layers, user_msg, available)
        except ContextOverflow:
            record(start, request.metrics, overflow=True, available=available)
            raise
        input_messages = msg_handler.sanitize_input_messages(list(iteration_messages))
        record(start, request.metrics, room=bool(user_msg.room_name), history=len(recent_messages), sent_estimate=estimate(input_messages),
               inputs=len(input_messages), **metrics, **stats)
        return tool_specs, instructions, iteration_messages, input_messages
