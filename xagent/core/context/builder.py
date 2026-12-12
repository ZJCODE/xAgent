"""Build a single initial prompt, without owning Agent or writing memory."""
import asyncio
from dataclasses import dataclass
from typing import Callable, Any
from pathlib import Path
from time import perf_counter

from .diagnostics import record

from ..config import AgentConfig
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
    tool_manager: Any
    workspace_dir: Path | None

    async def build(self, request: ContextRequest):
        start = perf_counter()
        msg_handler = request.handler
        user_msg = request.message
        user_id = request.user_id
        channel_instructions = request.channel_instructions

        async def history_context():
            # Read coverage before history so the snapshot cannot cover newer
            # messages than the history used to build this turn.
            view = await self.working_context_for_turn()
            recent = await msg_handler.get_recent_messages(
                limit=AgentConfig.history_fetch_depth(self.recent_messages), current_message=user_msg,
            )
            relationships = await self.relationship_context_for_turn(
                user_msg=user_msg, user_id=user_id, recent_messages=recent,
            )
            return view, recent, relationships

        if user_msg.room_name and (user_msg.metadata or {}).get("room_scoped"):
            working_context = WorkingContextView()
            recent_messages = [user_msg]
            relationship_context = memory_context = notebook_context = ""
            skills_catalog = await asyncio.to_thread(self.skills_catalog_context)
        else:
            reads = [
                asyncio.create_task(history_context()),
                asyncio.create_task(self.memory_handler.get_recent_context()),
                asyncio.create_task(self.notebook_context_for_turn(user_msg)),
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
        turn_channel = getattr(user_msg, "channel", None)
        select_names = getattr(self.tool_manager, "select_tool_names", None)
        select_specs = getattr(self.tool_manager, "select_tool_specs", None)
        tool_names = (
            select_names(channel=turn_channel)
            if callable(select_names)
            else list(self.tool_manager._tools)
        )
        tool_specs = (
            select_specs(channel=turn_channel)
            if callable(select_specs)
            else self.tool_manager.cached_tool_specs
        )
        workspace_context = self.workspace_context(tool_names)
        instructions = msg_handler.build_instruction_messages(
            tool_names=tool_names,
            skills_catalog=skills_catalog,
            supports_vision=self.supports_vision,
            workspace_context=workspace_context,
        )
        iteration_messages = msg_handler.build_turn_context_messages(
            recent_messages,
            current_user_id=user_id,
            memory_context=memory_context,
            relationship_context=relationship_context,
            notebook_context=notebook_context,
            max_messages=self.recent_messages,
            include_images=self.supports_vision,
            workspace_dir=self.workspace_dir,
            current_message=user_msg,
            channel_instructions=channel_instructions,
            working_summary=working_context.summary,
            covers_through_cursor=working_context.covers_through_cursor,
            prompt_registry=getattr(msg_handler, "prompt_registry", None),
        )
        input_messages = msg_handler.sanitize_input_messages(list(iteration_messages))
        record(start, history=len(recent_messages), inputs=len(input_messages))
        return tool_specs, instructions, iteration_messages, input_messages
