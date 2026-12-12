"""Build a single initial prompt, without owning Agent or writing memory."""
import asyncio
import os
from dataclasses import dataclass
from typing import Callable, Any
from pathlib import Path
from time import perf_counter

from .audience import memory_scope
from .budget import Budget, ContextOverflow, estimate, fit
from .sharing import MEMORY_TOOLS, eligible, private_history
from ...schemas import RoleType
from .diagnostics import record
from .retrieval import recall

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
    output_tokens: int
    finish_spec: dict

    async def build(self, request: ContextRequest):
        start = perf_counter()
        mode = os.getenv("XAGENT_CONTEXT_MODE", "legacy")
        if mode not in {"legacy", "shadow", "dynamic"}:
            mode = "legacy"
        msg_handler = request.handler
        user_msg = request.message
        user_id = request.user_id
        channel_instructions = request.channel_instructions

        storage = getattr(msg_handler, "message_storage", None)
        relationships_store = getattr(self.memory_handler, "relationship_store", None)
        mixed = False
        if mode == "dynamic" and user_msg.role == RoleType.USER and not user_msg.room_name:
            check = getattr(storage, "has_other_audiences", None)
            mixed = (not eligible(user_msg) or user_msg.channel == "feishu"
                     or not callable(check) or await check(user_msg))

        async def diary():
            if mixed:
                return ""
            return await self.memory_handler.get_recent_context()

        async def notebook():
            with memory_scope(user_msg, storage, relationships_store):
                return await self.notebook_context_for_turn(user_msg)

        async def history_context():
            # Read coverage before history so the snapshot cannot cover newer
            # messages than the history used to build this turn.
            view = WorkingContextView() if mixed else await self.working_context_for_turn()
            recent = await msg_handler.get_recent_messages(
                limit=AgentConfig.history_fetch_depth(self.recent_messages), current_message=user_msg,
            )
            if mixed:
                recent = private_history(user_msg, recent, relationships_store)
            with memory_scope(user_msg, storage, relationships_store):
                relationships = await self.relationship_context_for_turn(
                    user_msg=user_msg, user_id=user_id, recent_messages=recent,
                )
            return view, recent, relationships

        if user_msg.room_name and (mode == "dynamic" or (user_msg.metadata or {}).get("room_scoped")):
            working_context = WorkingContextView()
            recent_messages = [user_msg]
            relationship_context = memory_context = notebook_context = ""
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
        if mode == "dynamic" and user_msg.room_name:
            from ..tooling.manager import ToolManager
            tool_names = [name for name in tool_names if name not in MEMORY_TOOLS]
            tool_specs = [spec for spec in tool_specs or []
                          if ToolManager._tool_spec_name(spec) not in MEMORY_TOOLS] or None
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
        metrics = {}
        if mode in ("dynamic", "shadow"):
            recalled, stats = await recall(
                request, recent_messages, getattr(self.memory_handler, "relationship_store", None),
                handler=self.memory_handler, existing="\n".join(str(v or "") for v in layers.values()),
            )
            proposed_layers = dict(layers, recalled=recalled)
            available = Budget.configured().available(
                [instructions, tool_specs, self.finish_spec], self.output_tokens)
            try:
                proposed, metrics = fit(render, recent_messages, proposed_layers, user_msg, available)
            except ContextOverflow:
                if mode == "dynamic":
                    record(start, request.metrics, mode=mode, overflow=True, available=available)
                    raise
                metrics = {"overflow": True}
            metrics.update(stats)
        iteration_messages = proposed if mode == "dynamic" else render(recent_messages, **layers)
        input_messages = msg_handler.sanitize_input_messages(list(iteration_messages))
        record(start, request.metrics, mode=mode, history=len(recent_messages),
               sent_estimate=estimate(input_messages), inputs=len(input_messages), **metrics)
        return tool_specs, instructions, iteration_messages, input_messages
