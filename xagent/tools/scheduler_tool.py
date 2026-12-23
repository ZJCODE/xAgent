"""Built-in tool for scheduled conversation tasks."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

from xagent.core.runtime import (
    delete_scheduled_task,
    duplicate_archived_task,
    enqueue_scheduled_task,
    get_scheduled_task,
    list_archived_task_records,
    list_task_records,
    pause_scheduled_task,
    resolve_scheduled_task_run_at,
    resume_scheduled_task,
    update_scheduled_task,
)
from xagent.core.runtime.tasks import schedule_target
from xagent.core.runtime.scheduler import MIN_INTERVAL_EVERY_SECONDS, interval_rule
from xagent.utils.tool_decorator import function_tool


def create_schedule_task_tool(*, tasks_dir: str):
    """Create a tool that manages scheduled tasks for the active channel."""
    task_root = Path(tasks_dir).expanduser().resolve()

    @function_tool(
        name="manage_scheduled_tasks",
        description="Manage scheduled messages, agent tasks and their runs.",
        # Keep accepting legacy top-level interval arguments on replay.
        exposed_parameters={
            "action", "task_type", "content", "run_at", "delay_seconds", "recurrence", "title",
            "task_id", "scope", "query", "limit", "run_id", "timezone", "execution",
        },
        param_descriptions={
            "action": "create requires task_type, content and one of run_at, delay_seconds or recurrence.",
            "task_type": "message = fixed text, agent = work when due.",
            "run_at": "Local YYYY-MM-DD HH:MM:SS.",
            "recurrence": (
                'kind + time (HH:MM:SS) for daily, weekly (weekdays:["mon"]) or monthly '
                '(day, -1 for last, or weekday + nth). '
                f'kind=interval requires every_seconds>={MIN_INTERVAL_EVERY_SECONDS} and user-specified '
                'duration_seconds or end_at. Optional start_at.'
            ),
            "run_id": "History ID for resolve (no resend) or retry.",
            "timezone": "IANA zone. Default: agent zone.",
            "execution": "max_lateness_seconds, block_on_uncertain.",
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
        recipient: Optional[str] = None,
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
                    context = schedule_target(recipient)
                    if context is None:
                        raise ValueError(
                            "No active delivery channel was available. "
                            "Create this reminder from a connected conversation "
                            "so it has a place to deliver when due."
                        )
                    task = enqueue_scheduled_task(
                        tasks_dir=task_root, title=title or "Reminder", content=content, task_type=task_type,
                        run_at=scheduled_at, recurrence=rules or None, timezone_name=timezone, execution=execution,
                        channel=context.channel, target=dict(context.target), user_id=context.user_id,
                        source=context.metadata, deduplicate=True,
                    )
                    if task.deduplicated:
                        return {
                            "ok": True, "action": "create", "deduplicated": True,
                            "task": task.to_task_view(), "tasks_dir": str(task_root),
                            "note": (
                                "An identical task is already scheduled; nothing new was created. "
                                f"Existing task_id={task.task_id} status={task.status}. "
                                "Use action=update to change it, or action=delete before creating a different one."
                            ),
                        }
            else:
                raise ValueError("action must be one of: create, list, duplicate, update, pause, resume, delete")
        except Exception as exc:
            return {"ok": False, "action": str(action or ""), "error": str(exc)}

        key = "deleted" if action == "delete" else "task"
        return {"ok": True, "action": action, key: task.to_task_view(), "tasks_dir": str(task_root)}

    return manage_scheduled_tasks
