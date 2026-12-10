"""Built-in tool for scheduled conversation tasks."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

from xagent.core.runtime import (
    current_delivery_context,
    delete_scheduled_task,
    duplicate_archived_task,
    enqueue_scheduled_task,
    find_duplicate_scheduled_task,
    get_scheduled_task,
    list_archived_task_records,
    list_task_records,
    pause_scheduled_task,
    resolve_scheduled_task_run_at,
    resume_scheduled_task,
    update_scheduled_task,
)
from xagent.core.runtime.scheduler import MIN_INTERVAL_EVERY_SECONDS, interval_rule
from xagent.utils.tool_decorator import function_tool


def create_schedule_task_tool(*, tasks_dir: str):
    """Create a tool that manages scheduled tasks for the active channel."""
    task_root = Path(tasks_dir).expanduser().resolve()

    @function_tool(
        name="manage_scheduled_tasks",
        description=(
            "Create, list, duplicate, update, pause, resume, or delete scheduled tasks "
            "(`message` for fixed text, `agent` for due-time work with tools/reasoning). "
            "Use `run_at`/`delay_seconds` for one-shot; `recurrence` (`daily`, `weekly`, `monthly`) for calendar repeats; "
            "or `interval_seconds` with an explicit `duration_seconds` or `end_at` (and optional `start_at`) for bounded intervals."
        ),
        param_descriptions={
            "action": "Create/list/update/pause/resume/delete/duplicate a task, inspect history, resolve a run without resending, or retry safe preparation/delivery.",
            "run_id": "Execution ID from history, required for resolve/retry_prepare/retry_delivery.",
            "timezone": "Optional IANA timezone, e.g. Asia/Shanghai; defaults to the Agent timezone at creation.",
            "execution": "Optional settings: max_lateness_seconds (default 86400), block_on_uncertain (default false).",
            "task_type": "'message' for fixed text, or 'agent' for a due-time agent turn.",
            "content": "Text to send or instruction to execute when due.",
            "run_at": "One-time local datetime, e.g. 20260601-143000 or 2026-06-01 14:30:00.",
            "delay_seconds": "One-time delay from now in seconds, or first run delay for interval schedules.",
            "recurrence": (
                "Structured recurrence rules. Examples: "
                "{\"kind\":\"daily\",\"time\":\"09:00:00\"}; "
                "{\"kind\":\"weekly\",\"time\":\"13:28:00\",\"weekdays\":[\"wed\",\"fri\"]}; "
                "{\"kind\":\"monthly\",\"time\":\"09:00:00\",\"day\":1}; "
                "{\"kind\":\"monthly\",\"time\":\"18:00:00\",\"day\":-1}; "
                "{\"kind\":\"monthly\",\"time\":\"10:00:00\",\"weekday\":\"mon\",\"nth\":2}; "
                "{\"kind\":\"monthly\",\"time\":\"10:00:00\",\"weekday\":\"fri\",\"nth\":-1}; "
                "{\"kind\":\"interval\",\"every_seconds\":600,\"end_at\":\"2026-06-01 12:00:00\"}. "
                "Monthly day and weekday/nth are mutually exclusive; day=-1 is month end; day=31 skips short months."
            ),
            "interval_seconds": (
                f"Repeat every N seconds (minimum {MIN_INTERVAL_EVERY_SECONDS} seconds). "
                "Requires user-provided duration_seconds or end_at."
            ),
            "duration_seconds": "Required for interval unless end_at is set. Must come from the user; do not invent.",
            "start_at": "Optional interval window start. Use for requests like from 10:00 to 12:00 every 10 minutes.",
            "end_at": "Required for interval unless duration_seconds is set. Must come from the user; do not invent.",
            "title": "Optional short label.",
            "task_id": "Task id for duplicate, update, pause, resume, or delete; obtain from list or create.",
            "scope": "List scope: current, scheduled, attention, or archive. Defaults to current.",
            "query": "Optional text filter for list.",
            "limit": "Maximum list results. Defaults to 20 for archive and 100 for current tasks.",
        },
    )
    def manage_scheduled_tasks(
        action: Literal["create", "list", "duplicate", "update", "pause", "resume", "delete", "history", "resolve", "retry_prepare", "retry_delivery"],
        task_type: Optional[Literal["message", "agent"]] = None,
        content: Optional[str] = None,
        run_at: Optional[str] = None,
        delay_seconds: Optional[int] = None,
        recurrence: Optional[list[dict]] = None,
        interval_seconds: Optional[int] = None,
        duration_seconds: Optional[int] = None,
        start_at: Optional[str] = None,
        end_at: Optional[str] = None,
        title: Optional[str] = None,
        task_id: Optional[str] = None,
        scope: Optional[Literal["current", "scheduled", "attention", "archive"]] = None,
        query: Optional[str] = None,
        limit: Optional[int] = None,
        run_id: Optional[str] = None,
        timezone: Optional[str] = None,
        execution: Optional[dict] = None,
    ) -> dict:
        if action in {"history", "resolve", "retry_prepare", "retry_delivery"}:
            from xagent.core.runtime.task_store import TaskStore
            from datetime import datetime, timezone as dt_timezone
            store = TaskStore(task_root)
            try:
                store.task(task_id or "")
                if action == "history":
                    return {"ok": True, "runs": [{k: v for k, v in run.items() if k != "snapshot"} for run in store.list_runs(task_id, max(1, min(limit or 20, 100)))]}
                operation = {"resolve": "resolve", "retry_prepare": "prepare", "retry_delivery": "deliver"}[action]
                run = store.act_on_run(task_id, run_id or "", operation, datetime.now(dt_timezone.utc))
                return {"ok": True, "run_id": run["id"], "status": run["status"]}
            except (ValueError, FileNotFoundError) as exc:
                return {"ok": False, "error": str(exc)}
        if action == "list":
            selected_scope = scope or "current"
            current_records = list_task_records(task_root)
            if selected_scope == "archive":
                records = list_archived_task_records(task_root)
            elif selected_scope == "scheduled":
                records = [record for record in current_records if record.is_scheduled]
            elif selected_scope == "attention":
                records = [record for record in current_records if record.needs_attention]
            else:
                records = current_records
            needle = str(query or "").strip().lower()
            tasks = [record.to_task_view() for record in records]
            if needle:
                tasks = [task for task in tasks if needle in str(task).lower()]
            result_limit = max(1, min(int(limit or (20 if selected_scope == "archive" else 100)), 100))
            total = len(tasks)
            tasks = tasks[:result_limit]
            return {
                "ok": True,
                "action": "list",
                "scope": selected_scope,
                "tasks": tasks,
                "total": total,
                "has_more": total > len(tasks),
                "tasks_dir": str(task_root),
            }

        try:
            if action == "delete":
                task = delete_scheduled_task(task_root, task_id or "")
            elif action == "pause":
                task = pause_scheduled_task(task_root, task_id or "")
            elif action == "resume":
                task = resume_scheduled_task(task_root, task_id or "")
            elif action == "update":
                task = update_scheduled_task(
                    task_root, task_id or "", title=title, content=content, task_type=task_type,
                    run_at=run_at, delay_seconds=delay_seconds, recurrence=recurrence,
                    interval_seconds=interval_seconds, duration_seconds=duration_seconds,
                    start_at=start_at, end_at=end_at, timezone_name=timezone, execution=execution,
                )
            elif action in {"create", "duplicate"}:
                duplicate = action == "duplicate"
                if duplicate:
                    timezone = timezone or get_scheduled_task(task_root, task_id or "").payload["timezone"]
                elif task_type is None:
                    raise ValueError("task_type is required for create.")

                if any(value is not None for value in (interval_seconds, duration_seconds, start_at, end_at)):
                    if recurrence is not None:
                        raise ValueError(
                            "recurrence cannot be combined with interval schedule fields" if duplicate else
                            "recurrence cannot be combined with interval_seconds, duration_seconds, or end_at"
                        )
                    if interval_seconds is None:
                        raise ValueError("interval_seconds is required for duplicated interval tasks" if duplicate
                                         else "interval_seconds is required for interval tasks")
                    if duration_seconds is None and end_at is None:
                        raise ValueError(
                            "duplicated interval tasks require duration_seconds or end_at" if duplicate else
                            "interval tasks require a user-provided duration_seconds or end_at; "
                            "ask the user how long to continue or when to stop before creating"
                        )
                    recurrence = [interval_rule(interval_seconds, start_at=start_at,
                                                duration_seconds=duration_seconds, end_at=end_at)]
                scheduled_at, rules = resolve_scheduled_task_run_at(
                    run_at=run_at, delay_seconds=delay_seconds, recurrence=recurrence, timezone_name=timezone,
                )
                if duplicate:
                    task = duplicate_archived_task(
                        task_root, task_id or "", title=title, content=content, task_type=task_type,
                        run_at=scheduled_at, recurrence=rules or None, timezone_name=timezone, execution=execution,
                    )
                else:
                    if not (content or "").strip():
                        raise ValueError("scheduled task content must not be empty")
                    context = current_delivery_context()
                    if context is None:
                        raise ValueError(
                            "No active delivery channel was available. "
                            "Create this reminder from Web Chat, Weixin, Voice, or CLI chat "
                            "so it has a place to deliver when due."
                        )
                    existing = find_duplicate_scheduled_task(
                        task_root, task_type=task_type, content=content, run_at=scheduled_at,
                        recurrence=rules or None, channel=context.channel, user_id=context.user_id,
                        timezone_name=timezone,
                    )
                    if existing is not None:
                        return {
                            "ok": True, "action": "create", "deduplicated": True,
                            "task": existing.to_task_view(), "tasks_dir": str(task_root),
                            "note": (
                                "An identical task is already scheduled; nothing new was created. "
                                f"Existing task_id={existing.task_id} status={existing.status}. "
                                "Use action=update to change it, or action=delete before creating a different one."
                            ),
                        }
                    task = enqueue_scheduled_task(
                        tasks_dir=task_root, title=title or "Reminder", content=content, task_type=task_type,
                        run_at=scheduled_at, recurrence=rules or None, timezone_name=timezone, execution=execution,
                        channel=context.channel, target=dict(context.target), user_id=context.user_id,
                        source=context.metadata,
                    )
            else:
                raise ValueError("action must be one of: create, list, duplicate, update, pause, resume, delete")
        except Exception as exc:
            return {"ok": False, "action": str(action or ""), "error": str(exc)}

        key = "deleted" if action == "delete" else "task"
        return {"ok": True, "action": action, key: task.to_task_view(), "tasks_dir": str(task_root)}

    return manage_scheduled_tasks
