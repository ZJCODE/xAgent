"""Admin routes for scheduled tasks."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import httpx
from fastapi import Body, FastAPI, HTTPException, Query

from ...core.runtime import (
    count_archived_task_records,
    delete_scheduled_task,
    duplicate_archived_task,
    enqueue_scheduled_task,
    get_scheduled_task,
    list_archived_task_records,
    list_task_records,
    pause_scheduled_task,
    resume_scheduled_task,
    update_scheduled_task,
)
from .admin_common import _resolve_task_schedule, _task_matches_query
from .models import TaskCreateInput, TaskDuplicateInput, TaskUpdateInput

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_task_routes(app: FastAPI, resolve_admin: Callable[[], "AdminService"]) -> None:

    @app.post("/api/tasks/{task_id}/retry", tags=["Monitoring"])
    async def tasks_retry(task_id: str):
        from ...core.runtime.tasks import retry_scheduled_task
        server = resolve_admin()
        try:
            task = retry_scheduled_task(server.tasks_dir, task_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    def _public_run(run):
        from ...core.runtime.tasks import _safe_error_summary
        result = {key: value for key, value in run.items() if key not in {"snapshot"}}
        if result.get("error"):
            result["error"] = _safe_error_summary(RuntimeError(result["error"]))
        from ...core.runtime.task_store import aware
        eligible = run["status"] == "failed" and datetime.now(timezone.utc) <= aware(run["expires_at"])
        result["can_retry_prepare"] = eligible and not run.get("result") and not run.get("unsafe_tools_started")
        result["can_retry_deliver"] = eligible and bool(run.get("result")) and not any(p["status"] in {"sending", "needs_review"} and p.get("uncertain_on_error", True) for p in run.get("deliveries", []))
        result["can_resolve"] = run["status"] in {"failed", "needs_review"} and not run.get("resolved_at")
        if "deliveries" in result:
            result["deliveries"] = [{key: part.get(key) for key in ("id", "status", "description", "error", "started_at", "finished_at")} for part in result["deliveries"]]
        return result

    @app.get("/api/tasks/{task_id}/runs", tags=["Monitoring"])
    async def task_runs(task_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        from ...core.runtime.task_store import TaskStore
        store = TaskStore(resolve_admin().tasks_dir)
        try:
            store.task(task_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        runs = store.list_runs(task_id, limit + 1, offset)
        return {"runs": [_public_run(run) for run in runs[:limit]], "has_more": len(runs) > limit}

    @app.get("/api/tasks/{task_id}/runs/{run_id}", tags=["Monitoring"])
    async def task_run_detail(task_id: str, run_id: str):
        from ...core.runtime.task_store import TaskStore
        try:
            return {"run": _public_run(TaskStore(resolve_admin().tasks_dir).get_run(task_id, run_id))}
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/tasks/{task_id}/runs/{run_id}/{action}", tags=["Monitoring"])
    async def task_run_action(task_id: str, run_id: str, action: str):
        from ...core.runtime.task_store import TaskStore
        try:
            run = TaskStore(resolve_admin().tasks_dir).act_on_run(task_id, run_id, action, datetime.now(timezone.utc))
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "ok", "run": _public_run(run)}

    @app.get("/api/tasks", tags=["Monitoring"])
    async def tasks_list(
        scope: str = Query("current", pattern="^(current|scheduled|attention|archive)$"),
        query: str = Query(""),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        server = resolve_admin()
        current_records = list_task_records(server.tasks_dir)
        scheduled_records = [record for record in current_records if record.status in {"active", "paused"}]
        attention_records = [record for record in current_records if record.status in {"failed", "needs_review"} or record.payload.get("unresolved_runs") or (record.payload.get("last_run_status") == "failed" and not record.payload.get("last_run_resolved"))]
        archive_records = list_archived_task_records(server.tasks_dir) if scope == "archive" else []
        archive_count = len(archive_records) if scope == "archive" else count_archived_task_records(server.tasks_dir)
        selected = {
            "current": [*scheduled_records, *(record for record in attention_records if record not in scheduled_records)],
            "scheduled": scheduled_records,
            "attention": sorted(
                attention_records,
                key=lambda record: str(record.payload.get("failed_at") or ""),
                reverse=True,
            ),
            "archive": archive_records,
        }[scope]
        views = [record.to_task_view() for record in selected]
        filtered = [view for view in views if _task_matches_query(view, query)]
        tasks = filtered[offset : offset + limit]
        return {
            "root": str(server.tasks_dir),
            "tasks": tasks,
            "total": len(filtered),
            "counts": {
                "scheduled": len(scheduled_records),
                "attention": len(attention_records),
                "archive": archive_count,
            },
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(tasks) < len(filtered),
        }

    @app.post("/api/tasks", tags=["Monitoring"], status_code=201)
    async def tasks_create(input_data: TaskCreateInput):
        server = resolve_admin()
        channel = str(input_data.channel or "api").strip().lower() or "api"
        if channel != "api":
            raise HTTPException(
                status_code=400,
                detail="HTTP create currently supports channel=api only; use chat to schedule weixin/voice tasks",
            )
        user_id = str(input_data.user_id or "web_user").strip() or "web_user"
        target = dict(input_data.target or {})
        target.setdefault("user_id", user_id)
        try:
            scheduled_at, normalized_recurrence = _resolve_task_schedule(input_data)
            task = enqueue_scheduled_task(
                task_type=input_data.task_type,
                content=input_data.content,
                run_at=scheduled_at,
                tasks_dir=server.tasks_dir,
                channel=channel,
                target=target,
                user_id=user_id,
                title=input_data.title or "Reminder",
                recurrence=normalized_recurrence or None,
                source={"source": "http", "client": "web"},
                timezone_name=input_data.timezone, execution=input_data.execution,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.post("/api/tasks/{task_id}/pause", tags=["Monitoring"])
    async def tasks_pause(task_id: str):
        server = resolve_admin()
        try:
            existing = get_scheduled_task(server.tasks_dir, task_id)
            if existing.status in {"completed", "failed"}:
                raise HTTPException(status_code=409, detail=f"task is immutable in {existing.status} state")
            task = pause_scheduled_task(server.tasks_dir, task_id)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.post("/api/tasks/{task_id}/resume", tags=["Monitoring"])
    async def tasks_resume(task_id: str):
        server = resolve_admin()
        try:
            existing = get_scheduled_task(server.tasks_dir, task_id)
            if existing.status in {"completed", "failed"}:
                raise HTTPException(status_code=409, detail=f"task is immutable in {existing.status} state")
            task = resume_scheduled_task(server.tasks_dir, task_id)
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.patch("/api/tasks/{task_id}", tags=["Monitoring"])
    async def tasks_update(task_id: str, input_data: TaskUpdateInput):
        server = resolve_admin()
        try:
            existing = get_scheduled_task(server.tasks_dir, task_id)
            if existing.status in {"completed", "failed"}:
                raise HTTPException(status_code=409, detail=f"task is immutable in {existing.status} state")
            task = update_scheduled_task(
                server.tasks_dir,
                task_id,
                title=input_data.title,
                content=input_data.content,
                task_type=input_data.task_type,
                run_at=input_data.run_at,
                delay_seconds=input_data.delay_seconds,
                recurrence=input_data.recurrence,
                interval_seconds=input_data.interval_seconds,
                duration_seconds=input_data.duration_seconds,
                start_at=input_data.start_at,
                end_at=input_data.end_at,
                timezone_name=input_data.timezone, execution=input_data.execution,            )
        except HTTPException:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.post("/api/tasks/{task_id}/duplicate", tags=["Monitoring"], status_code=201)
    async def tasks_duplicate(task_id: str, input_data: TaskDuplicateInput):
        server = resolve_admin()
        try:
            original = get_scheduled_task(server.tasks_dir, task_id)
            if input_data.timezone is None:
                input_data = input_data.model_copy(update={"timezone": original.payload["timezone"]})
            scheduled_at, normalized_recurrence = _resolve_task_schedule(input_data)
            task = duplicate_archived_task(
                server.tasks_dir,
                task_id,
                run_at=scheduled_at,
                recurrence=normalized_recurrence or None,
                title=input_data.title,
                content=input_data.content,
                task_type=input_data.task_type,
                timezone_name=input_data.timezone, execution=input_data.execution,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            status_code = 409 if "only completed archived" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.delete("/api/tasks/delete", tags=["Monitoring"])
    async def tasks_delete(task_id: str = Query(..., description="Stable scheduled task id")):
        server = resolve_admin()
        try:
            task = delete_scheduled_task(server.tasks_dir, task_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "deleted": task.to_task_view()}
