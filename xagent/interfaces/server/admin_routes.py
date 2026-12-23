"""Monitoring and admin routes for the HTTP server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import yaml as pyyaml
import httpx
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, UploadFile
from starlette.responses import JSONResponse

from ...components.memory import RelationshipStore
from ...core.config import AgentConfig
from ...interfaces.cli.config_editor import (
    apply_agent_edit_setup,
    build_agent_edit_setup_schema,
    load_config,
    validate_config,
    write_config,
)
from ...utils.file_metadata import search_files
from .files import FileTree
from .models import (
    ConfigInput,
    IdentityInput,
    PermissionInput,
    SkillCreateInput,
    SkillStateInput,
    SkillWriteInput,
    TaskCreateInput,
    TaskDuplicateInput,
    TaskUpdateInput,
    WorkspaceWriteInput,
)
from .serializers import message_item, message_search_result
from ...core.runtime import (
    count_archived_task_records,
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
from ...core.runtime.scheduler import interval_rule
from ...schemas.attachment import (
    DEFAULT_WEB_ATTACHMENT_DIR,
    DEFAULT_WEB_IMAGE_DIR,
    MAX_ATTACHMENT_BYTES,
    safe_attachment_filename,
)
from ...utils.image_utils import (
    MAX_IMAGE_BYTES,
    SUPPORTED_UPLOAD_IMAGE_MIME_TYPES,
    detect_image_mime,
    workspace_blob_url,
)

if TYPE_CHECKING:
    from .admin_service import AdminService


SENSITIVE_FIELD_SUFFIXES = {"api_key", "secret_key", "app_secret"}
MASK_SENTINEL = "****"

WORKSPACE_TEXT_READ_LIMIT = 1_000_000
WORKSPACE_SEARCH_TEXT_LIMIT = 2_000_000


def _resolve_task_schedule(input_data: Any):
    recurrence = input_data.recurrence
    interval_fields = (
        input_data.interval_seconds is not None
        or input_data.duration_seconds is not None
        or input_data.start_at is not None
        or input_data.end_at is not None
    )
    if recurrence is not None and interval_fields:
        raise ValueError("recurrence cannot be combined with interval schedule fields")
    if recurrence is None and interval_fields:
        if input_data.interval_seconds is None:
            raise ValueError("interval_seconds is required for interval tasks")
        if input_data.duration_seconds is None and input_data.end_at is None:
            raise ValueError("interval tasks require a user-provided duration_seconds or end_at")
        recurrence = [interval_rule(
            input_data.interval_seconds, start_at=input_data.start_at,
            duration_seconds=input_data.duration_seconds, end_at=input_data.end_at,
        )]
    from ...core.runtime.task_store import system_timezone, validate_timezone
    from zoneinfo import ZoneInfo
    local_now = datetime.now(ZoneInfo(validate_timezone(getattr(input_data, "timezone", None) or system_timezone()))).replace(tzinfo=None)
    return resolve_scheduled_task_run_at(
        now=local_now,
        timezone_name=getattr(input_data, "timezone", None),
        run_at=input_data.run_at,
        delay_seconds=input_data.delay_seconds,
        recurrence=recurrence,
    )


def _task_matches_query(view: dict[str, Any], query: str) -> bool:
    needle = query.strip().lower()
    if not needle:
        return True
    return needle in json.dumps(view, ensure_ascii=False, sort_keys=True, default=str).lower()


def _mask_sensitive_fields(data: dict) -> dict:
    """Return a deep copy with sensitive values replaced by MASK_SENTINEL."""
    masked: dict = {}
    for key, value in data.items():
        if key in SENSITIVE_FIELD_SUFFIXES and isinstance(value, str) and value:
            masked[key] = MASK_SENTINEL
        elif isinstance(value, dict):
            masked[key] = _mask_sensitive_fields(value)
        else:
            masked[key] = value
    return masked


def _unmask_sensitive_fields(new_data: dict, current_data: dict) -> None:
    """Restore MASK_SENTINEL values from current_data in-place."""
    for key in list(new_data.keys()):
        if key in SENSITIVE_FIELD_SUFFIXES and new_data.get(key) == MASK_SENTINEL:
            if isinstance(current_data, dict):
                current_value = current_data.get(key)
                if current_value:
                    new_data[key] = current_value
    for key in new_data:
        if isinstance(new_data[key], dict) and isinstance(current_data.get(key), dict):
            _unmask_sensitive_fields(new_data[key], current_data[key])


def register_admin_routes(
    app: FastAPI,
    resolve_admin: Callable[[], "AdminService"],
    *,
    on_config_written: Callable[[], None] | None = None,
    workspace_text_limit: int = WORKSPACE_TEXT_READ_LIMIT,
    workspace_search_text_limit: int = WORKSPACE_SEARCH_TEXT_LIMIT,
) -> None:
    from .admin_access import register_admin_access
    register_admin_access(app, resolve_admin)
    from .device_admin import register_device_admin_routes
    register_device_admin_routes(app, resolve_admin)
    @app.middleware("http")
    async def task_storage_boundary(request, call_next):
        import sqlite3
        from ...core.runtime.ownership import RuntimeAlreadyRunning
        from ...core.runtime.task_store import TaskStorageError
        try:
            return await call_next(request)
        except (sqlite3.Error, OSError, TaskStorageError, RuntimeAlreadyRunning) as exc:
            if not request.url.path.startswith("/api/tasks"):
                raise
            return JSONResponse({"detail": f"Task storage is unavailable; scheduling has not been acknowledged: {exc}"}, status_code=503)

    def _notify_config_written() -> None:
        if on_config_written is not None:
            on_config_written()

    from .voice_settings import register_voice_settings_routes
    register_voice_settings_routes(app, resolve_admin, _notify_config_written)

    @app.post("/api/channels/{channel}/setup", tags=["Setup"])
    async def owned_channel_setup(channel: str, input_data: Dict[str, Any] = Body(default_factory=dict)):
        from ..cli.setup import apply_channel_setup
        server = resolve_admin()
        try:
            result = apply_channel_setup(channel=channel, config_dir=Path(server.config_dir),
                                         selection_data=input_data.get("selection") or {},
                                         force=bool(input_data.get("force", False)))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _notify_config_written()
        return {"status": "ok", "setup": result, "needs_restart": True}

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

    @app.get("/api/agent/info", tags=["Monitoring"])
    async def agent_info():
        server = resolve_admin()
        if getattr(server, "offline", False):
            from ...core.runtime.client import RuntimeClient, RuntimeUnavailable
            from ...core.runtime.ownership import runtime_is_active

            if runtime_is_active(server.config_dir):
                try:
                    # The private socket remains available when the public API
                    # is disabled. Prefer the actual tools loaded by the owner.
                    response = await RuntimeClient(server.config_dir).request(
                        "GET", "/api/agent/info", timeout=1.5,
                    )
                    return response.json()
                except (RuntimeUnavailable, httpx.HTTPError):
                    # Startup/shutdown can temporarily leave no control socket.
                    # Keep offline browsing useful without starting a model.
                    pass
        memory_dir = str(server._get_memory_root())
        storage_info = server.message_storage.get_stream_info() if hasattr(server.message_storage, "get_stream_info") else {}
        identity = server._get_agent_identity()
        try:
            identity_path = server._get_identity_path()
            identity_path_value = str(identity_path)
            identity_editable = True
        except HTTPException:
            identity_path_value = ""
            identity_editable = False
        provider_cfg = server.config.get("provider") if isinstance(server.config, dict) else {}
        provider_name = provider_cfg.get("name") if isinstance(provider_cfg, dict) else None
        tool_names = server._get_agent_tool_names()
        supports_vision = bool(getattr(server.agent, "supports_vision", True))
        skills_root = server._get_skills_root()
        return {
            "provider": provider_name or "",
            "model": server.agent.model,
            "workspace": str(getattr(server, "workspace", "")),
            "workspace_dir": str(server._get_workspace_root()),
            "skills_dir": str(skills_root),
            "memory_dir": memory_dir,
            "message_storage": storage_info,
            "tools": tool_names,
            "tools_source": "configured" if server.offline else "runtime",
            "capabilities": {
                "vision": supports_vision,
                "vision_input": supports_vision,
                "web_search": "web_search" in tool_names,
            },
            "identity": identity,
            "identity_file": server.identity_path.name if hasattr(server, "identity_path") else "identity.md",
            "identity_path": identity_path_value,
            "identity_editable": identity_editable,
            "system_prompt": identity,
        }

    @app.get("/api/tasks", tags=["Monitoring"])
    async def tasks_list(
        scope: str = Query("current", pattern="^(current|scheduled|attention|archive)$"),
        query: str = Query(""),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        server = resolve_admin()
        current_records = list_task_records(server.tasks_dir)
        scheduled_records = [record for record in current_records if record.is_scheduled]
        attention_records = [record for record in current_records if record.needs_attention]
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
                detail="HTTP create currently supports channel=api only; use chat to schedule Feishu, Weixin, or voice tasks",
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

    def edit_task(task_id: str, operation, **changes):
        server = resolve_admin()
        try:
            existing = get_scheduled_task(server.tasks_dir, task_id)
            if existing.status in {"completed", "failed"}:
                raise HTTPException(status_code=409, detail=f"task is immutable in {existing.status} state")
            task = operation(server.tasks_dir, task_id, **changes)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "task": task.to_task_view()}

    @app.post("/api/tasks/{task_id}/pause", tags=["Monitoring"])
    async def tasks_pause(task_id: str):
        return edit_task(task_id, pause_scheduled_task)

    @app.post("/api/tasks/{task_id}/resume", tags=["Monitoring"])
    async def tasks_resume(task_id: str):
        return edit_task(task_id, resume_scheduled_task)

    @app.patch("/api/tasks/{task_id}", tags=["Monitoring"])
    async def tasks_update(task_id: str, input_data: TaskUpdateInput):
        return edit_task(task_id, update_scheduled_task, timezone_name=input_data.timezone,
                         **input_data.model_dump(exclude={"timezone"}))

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

    @app.get("/api/agent/identity", tags=["Monitoring"])
    async def agent_identity():
        server = resolve_admin()
        identity_path = server._get_identity_path()
        if not identity_path.is_file():
            raise HTTPException(status_code=404, detail="identity.md not found")
        content = identity_path.read_text(encoding="utf-8")
        return {
            "identity": content,
            "path": str(identity_path),
            "filename": identity_path.name,
            "modified": identity_path.stat().st_mtime,
        }

    @app.put("/api/agent/identity", tags=["Monitoring"])
    async def update_agent_identity(input_data: IdentityInput):
        server = resolve_admin()
        identity = input_data.identity.strip()
        if not identity:
            raise HTTPException(status_code=400, detail="Identity cannot be empty")

        identity_path = server._get_identity_path()
        identity_path.parent.mkdir(parents=True, exist_ok=True)
        file_content = f"{identity}\n"
        from ..cli.config_editor import write_secret_file
        write_secret_file(identity_path, file_content)
        server._set_agent_identity(identity)

        return {
            "status": "ok",
            "identity": file_content,
            "needs_restart": True,
            "path": str(identity_path),
            "filename": identity_path.name,
            "modified": identity_path.stat().st_mtime,
        }

    async def _permissions(server, config):
        from ...tools.workspace_sandbox import sandbox_available
        from ...core.runtime.subconscious import load_ledger, resolve_ledger_path

        try:
            validate_config(config)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        section = config.get("agent") or {}
        keys = ("subconscious_tools_enabled", "allow_outside_workspace")
        saved = {key: section.get(key) is True for key in keys}
        active = None if server.offline else {key: getattr(server.agent, key, False) is True for key in keys}
        shell = None
        if active is not None:
            if active["allow_outside_workspace"]:
                shell = "host"
            else:
                available = await asyncio.to_thread(sandbox_available, server.workspace_dir)
                shell = "sandbox" if available else "unavailable"
        ledger = await asyncio.to_thread(load_ledger, resolve_ledger_path(server.workspace))
        return {
            "saved": saved, "active": active, "shell": shell,
            "activity": ledger.get("activity", [])[-5:][::-1],
            "wake_enabled": section.get("subconscious_interval_seconds", AgentConfig.SUBCONSCIOUS_INTERVAL_SECONDS) > 0
                            and (config.get("runtime") or {}).get("heartbeat_enabled", True),
        }

    @app.get("/api/agent/permissions", tags=["Monitoring"])
    async def agent_permissions():
        server = resolve_admin()
        return await _permissions(server, load_config(server.config_dir))

    @app.patch("/api/agent/permissions", tags=["Monitoring"])
    async def change_permission(update: PermissionInput):
        server = resolve_admin()
        config = load_config(server.config_dir)
        if config.get("agent") is None:
            config["agent"] = {}
        try:
            validate_config(config)
            config["agent"][update.permission] = update.enabled
            write_config(server.config_dir, config)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        server.config = config
        _notify_config_written()
        return await _permissions(server, config)

    @app.get("/api/agent/config", tags=["Monitoring"])
    async def agent_config():
        server = resolve_admin()
        config_path = Path(server.config_path).expanduser().resolve()
        if not config_path.is_file():
            raise HTTPException(status_code=404, detail="config.yaml not found")

        server.config = load_config(Path(server.config_dir))
        masked = _mask_sensitive_fields(server.config)
        yaml_str = pyyaml.safe_dump(masked, sort_keys=False, allow_unicode=False)

        return {
            "config": yaml_str,
            "path": str(config_path),
            "filename": config_path.name,
            "modified": config_path.stat().st_mtime,
        }

    @app.put("/api/agent/config", tags=["Monitoring"])
    async def update_agent_config(input_data: ConfigInput):
        server = resolve_admin()
        try:
            new_data = pyyaml.safe_load(input_data.config)
        except pyyaml.YAMLError as e:
            raise HTTPException(status_code=400, detail=f"Invalid YAML: {e}")

        if not isinstance(new_data, dict):
            raise HTTPException(status_code=400, detail="Config must be a mapping (dictionary)")

        server.config = load_config(Path(server.config_dir))
        _unmask_sensitive_fields(new_data, server.config)

        try:
            validate_config(new_data)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        try:
            write_config(server.config_dir, new_data)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        server.config = new_data
        _notify_config_written()

        config_path = Path(server.config_path).expanduser().resolve()
        masked = _mask_sensitive_fields(new_data)
        masked_yaml = pyyaml.safe_dump(masked, sort_keys=False, allow_unicode=False)

        return {
            "status": "ok",
            "config": masked_yaml,
            "needs_restart": True,
            "path": str(config_path),
            "filename": config_path.name,
            "modified": config_path.stat().st_mtime,
        }

    @app.get("/api/agent/setup-schema", tags=["Setup"])
    async def agent_edit_setup_schema():
        server = resolve_admin()
        try:
            config = load_config(Path(server.config_dir))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return build_agent_edit_setup_schema(config)

    @app.post("/api/agent/setup/{feature}", tags=["Setup"])
    async def agent_edit_setup_feature(
        feature: str,
        input_data: Dict[str, Any] = Body(default_factory=dict),
    ):
        server = resolve_admin()
        selection = input_data if isinstance(input_data, dict) else {}
        try:
            result = apply_agent_edit_setup(Path(server.config_dir), feature, selection)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            server.config = load_config(Path(server.config_dir))
        except Exception:
            pass
        _notify_config_written()
        return result

    @app.get("/api/memory/tree", tags=["Monitoring"])
    async def memory_tree(
        path: str = Query("", description="Optional relative directory path inside memory root"),
        depth: Optional[int] = Query(None, ge=1, le=32, description="Optional maximum directory traversal depth"),
    ):
        server = resolve_admin()
        memory_dir = server._get_memory_root().resolve()
        normalized_path = path.strip("/")
        if not memory_dir.is_dir():
            return {"path": normalized_path, "tree": []}

        def _load_memory_tree() -> List[Dict[str, Any]]:
            browser = FileTree(memory_dir, memory=True)
            allowed_scopes = [scope.resolve() for scope in server._memory_scope_roots(memory_dir)]
            if normalized_path:
                target = (memory_dir / normalized_path).resolve()
                if not target.is_relative_to(memory_dir) or not any(
                    target == scope or target.is_relative_to(scope) for scope in allowed_scopes
                ):
                    raise HTTPException(status_code=403, detail="Access denied")
                if not target.exists():
                    raise HTTPException(status_code=404, detail="Directory not found")
                if not target.is_dir():
                    raise HTTPException(status_code=400, detail="Path is not a directory")
                return browser.scan(target, depth)

            tree: List[Dict[str, Any]] = []
            for scope_root in server._memory_scope_roots(memory_dir):
                if not scope_root.is_dir():
                    continue
                resolved_scope = scope_root.resolve()
                item: Dict[str, Any] = {
                    "name": scope_root.name,
                    "path": scope_root.name,
                    "type": "dir",
                }
                item.update(browser.directory_children(resolved_scope, depth))
                tree.append(item)
            return tree

        tree = await asyncio.to_thread(_load_memory_tree)
        return {"path": normalized_path, "tree": tree}

    @app.get("/api/memory/read", tags=["Monitoring"])
    async def memory_read(path: str = Query(..., description="Relative path inside memory directory")):
        server = resolve_admin()
        memory_dir = server._get_memory_root().resolve()

        def _read_memory_file() -> Dict[str, Any]:
            requested = (memory_dir / path).resolve()
            if not requested.is_relative_to(memory_dir):
                raise HTTPException(status_code=403, detail="Access denied")
            if not requested.is_file():
                raise HTTPException(status_code=404, detail="File not found")
            if requested.suffix != ".md":
                raise HTTPException(status_code=403, detail="Only markdown files can be read")
            content = requested.read_text(encoding="utf-8")
            result = {
                "name": requested.name,
                "path": str(requested.relative_to(memory_dir)),
                "content": content,
                "modified": requested.stat().st_mtime,
            }
            if requested.is_relative_to(memory_dir / AgentConfig.RELATIONSHIPS_DIRNAME):
                try:
                    result["display_body"] = RelationshipStore.parse(content).body
                except ValueError:
                    pass  # The file browser can still show the original metadata for repair.
            return result

        return await asyncio.to_thread(_read_memory_file)

    @app.get("/api/memory/search", tags=["Monitoring"])
    async def memory_search(
        query: str = Query(..., min_length=1, description="Search text for memory file names or file content"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        memory_dir = server._get_memory_root().resolve()

        def _search_memory_files() -> List[Dict[str, Any]]:
            candidates = (
                path for scope in server._memory_scope_roots(memory_dir) if scope.is_dir()
                for path in sorted(scope.rglob("*.md"))
            )
            return search_files(
                candidates, memory_dir, query, limit=limit, match_empty_content=False,
                describe=lambda path: {"path": str(path.relative_to(memory_dir)),
                                       "name": path.name, "modified": path.stat().st_mtime},
            )

        results = await asyncio.to_thread(_search_memory_files)
        return {
            "query": query,
            "results": results,
        }

    @app.get("/api/workspace/tree", tags=["Monitoring"])
    async def workspace_tree(
        path: str = Query("", description="Optional relative directory path inside workspace"),
        depth: Optional[int] = Query(None, ge=1, le=32, description="Optional maximum directory traversal depth"),
    ):
        server = resolve_admin()
        workspace_files = server._workspace_files()
        normalized_path = path.strip("/")
        tree = await asyncio.to_thread(
            workspace_files.list_tree,
            normalized_path,
            max_depth=depth,
        )
        return {
            "root": str(workspace_files.root),
            "path": normalized_path,
            "tree": tree,
        }

    @app.get("/api/workspace/read", tags=["Monitoring"])
    async def workspace_read(path: str = Query(..., description="Relative path inside workspace directory")):
        server = resolve_admin()
        return await asyncio.to_thread(server._workspace_files().read, path, text_limit=workspace_text_limit)

    @app.get("/api/workspace/blob", tags=["Monitoring"])
    async def workspace_blob(path: str = Query(..., description="Relative path inside workspace directory")):
        server = resolve_admin()
        requested = server._workspace_files().resolve_path(path)
        if not requested.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        mime_type, _ = mimetypes.guess_type(requested.name)
        from fastapi.responses import FileResponse

        return FileResponse(str(requested), media_type=mime_type or "application/octet-stream", filename=requested.name)

    @app.get("/api/workspace/search", tags=["Monitoring"])
    async def workspace_search(
        query: str = Query(..., min_length=1, description="Search text for workspace file names or file content"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        results = await asyncio.to_thread(
            server._workspace_files().search,
            query,
            limit=limit,
            text_limit=workspace_search_text_limit,
        )
        return {"query": query, "results": results}

    @app.put("/api/workspace/write", tags=["Monitoring"])
    async def workspace_write(input_data: WorkspaceWriteInput):
        server = resolve_admin()
        metadata = server._workspace_files().write_text(
            input_data.path,
            content=input_data.content,
            create_parents=input_data.create_parents,
        )
        return {"status": "ok", **metadata}

    @app.delete("/api/workspace/delete", tags=["Monitoring"])
    async def workspace_delete(
        path: str = Query(..., description="Relative path inside workspace directory"),
        recursive: bool = Query(False, description="Allow deleting non-empty directories"),
    ):
        server = resolve_admin()
        metadata = server._workspace_files().delete(path, recursive=recursive)
        return {"status": "ok", "deleted": metadata}

    @app.post("/api/workspace/upload", tags=["Monitoring"])
    async def workspace_upload(
        file: UploadFile = File(...),
        path: str = Form("", description="Optional relative target path or directory inside workspace"),
    ):
        server = resolve_admin()
        workspace_files = server._workspace_files()
        raw_target = path.strip()
        filename = safe_attachment_filename(file.filename or "upload.bin")
        content = await file.read()
        content_type = (file.content_type or "").split(";", 1)[0].strip().lower()
        detected_mime_type = detect_image_mime(content)
        guessed_mime_type, _ = mimetypes.guess_type(filename)
        looks_like_image = bool(
            detected_mime_type
            or content_type.startswith("image/")
            or (guessed_mime_type and guessed_mime_type.startswith("image/"))
        )
        if looks_like_image:
            if not detected_mime_type:
                raise HTTPException(status_code=415, detail="Uploaded image data is not a supported PNG, JPEG, or WebP file")
            if len(content) > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="Image upload exceeds 10MB")
            if detected_mime_type not in SUPPORTED_UPLOAD_IMAGE_MIME_TYPES:
                allowed = ", ".join(sorted(SUPPORTED_UPLOAD_IMAGE_MIME_TYPES))
                raise HTTPException(status_code=415, detail=f"Unsupported image MIME type; allowed: {allowed}")
        elif len(content) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail="File upload exceeds 50MB")
        if raw_target:
            requested = workspace_files.resolve_upload_path(raw_target, filename)
        else:
            directory = DEFAULT_WEB_IMAGE_DIR if looks_like_image else DEFAULT_WEB_ATTACHMENT_DIR
            requested = workspace_files.resolve_upload_path(
                f"{directory}/",
                _content_addressed_upload_name(filename, content),
            )
        requested.parent.mkdir(parents=True, exist_ok=True)
        requested.write_bytes(content)
        metadata = workspace_files.metadata(requested)
        return {"status": "ok", **metadata, "blob_url": workspace_blob_url(metadata["path"])}

    @contextmanager
    def skills_storage():
        server = resolve_admin()
        try:
            yield server._get_skills_storage()
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.get("/api/skills/info", tags=["Monitoring"])
    async def skills_info():
        with skills_storage() as storage:
            return storage.info()

    @app.get("/api/skills/tree", tags=["Monitoring"])
    async def skills_tree():
        server = resolve_admin()
        storage = server._get_skills_storage()
        return {
            "root": str(storage.root),
            "tree": storage.tree(),
            "skills": [skill.to_dict() for skill in storage.list_skills(include_disabled=True, include_invalid=True)],
        }

    @app.get("/api/skills/read", tags=["Monitoring"])
    async def skills_read(path: str = Query(..., description="Relative path inside skills directory")):
        with skills_storage() as storage:
            return storage.read_file(path)

    @app.get("/api/skills/search", tags=["Monitoring"])
    async def skills_search(
        query: str = Query(..., min_length=1, description="Search text for skill file names or file content"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        with skills_storage() as storage:
            return storage.search(query, limit=limit)

    @app.post("/api/skills/create", tags=["Monitoring"])
    async def skills_create(input_data: SkillCreateInput):
        with skills_storage() as storage:
            skill = storage.create_skill(
                name=input_data.name.strip(),
                description=input_data.description.strip(),
                body=input_data.body,
                license=input_data.license,
                compatibility=input_data.compatibility,
                metadata=input_data.metadata,
                allowed_tools=input_data.allowed_tools,
            )
            return {"status": "ok", "skill": skill.to_dict()}

    @app.put("/api/skills/write", tags=["Monitoring"])
    async def skills_write(input_data: SkillWriteInput):
        with skills_storage() as storage:
            parts = Path(input_data.path).parts
            if len(parts) != 2 or parts[0] in {".", ".."} or parts[1] != "SKILL.md":
                raise PermissionError("Only the root SKILL.md of an existing skill can be edited")
            storage.read_file(input_data.path)
            result = storage.write_file(
                input_data.path,
                input_data.content,
                create_parents=False,
                expected_revision=input_data.expected_revision,
            )
            return {"status": "ok", **result}

    @app.delete("/api/skills/delete", tags=["Monitoring"])
    async def skills_delete(
        path: str = Query(..., description="Relative path inside skills directory"),
        recursive: bool = Query(False, description="Allow deleting directories recursively"),
    ):
        with skills_storage() as storage:
            deleted = storage.delete_path(path, recursive=recursive)
            return {"status": "ok", "deleted": deleted}

    @app.put("/api/skills/state", tags=["Monitoring"])
    async def skills_state(input_data: SkillStateInput):
        with skills_storage() as storage:
            skill = storage.set_enabled(input_data.name, input_data.enabled)
            return {"status": "ok", "skill": skill.to_dict()}

    @app.get("/api/skills/validate", tags=["Monitoring"])
    async def skills_validate(name: Optional[str] = Query(None, description="Optional skill name to validate")):
        with skills_storage() as storage:
            if name:
                return storage.validate_skill(name)
            return storage.validate_all()

    @app.get("/api/messages", tags=["Monitoring"])
    async def get_messages(
        count: int = Query(50, ge=1, le=500, description="Number of messages to retrieve"),
        offset: int = Query(0, ge=0, description="Number of recent messages to skip"),
    ):
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        messages = await server.message_storage.get_messages(count=count, offset=offset)
        items = [message_item(msg) for msg in messages]
        items.reverse()
        return {
            "messages": items,
            "total": total,
            "count": count,
            "offset": offset,
            "has_more": offset + count < total,
        }

    @app.get("/api/messages/pushes", tags=["Monitoring"])
    async def get_pushes(user_id: str, after: Optional[int] = Query(None, ge=0)):
        storage = resolve_admin().message_storage
        latest = await storage.get_latest_message_cursor()
        if after is None or after >= latest:
            return {"messages": [], "cursor": latest, "has_more": False}
        end = min(after + 500, latest)
        rows = await storage.get_messages_in_cursor_range(after, end)
        items = [message_item(m) for m in rows if m.channel == "api" and m.recipient_id == user_id
                 and m.role.value == "assistant" and m.type.value == "message"
                 and ((m.metadata or {}).get("subconscious") or (m.metadata or {}).get("scheduled_run_id"))]
        return {"messages": items, "cursor": end, "has_more": end < latest}

    @app.get("/api/messages/search", tags=["Monitoring"])
    async def search_messages(
        query: str = Query(..., min_length=1, description="Search text for message content and metadata"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        if total <= 0 or not hasattr(server.message_storage, "get_messages"):
            return {"query": query, "results": []}

        messages = await server.message_storage.get_messages(count=total, offset=0)
        results: List[Dict[str, Any]] = []
        for message in reversed(messages):
            match = message_search_result(message, query)
            if match is None:
                continue
            results.append(match)
            if len(results) >= limit:
                break

        return {"query": query, "results": results}

    @app.get("/api/messages/stats", tags=["Monitoring"])
    async def messages_stats():
        server = resolve_admin()
        total = await server.message_storage.get_message_count()
        storage_info = server.message_storage.get_stream_info() if hasattr(server.message_storage, "get_stream_info") else {}
        result: Dict[str, Any] = {"total": total, "storage": storage_info}
        if total > 0:
            oldest_task = server.message_storage.get_messages(count=1, offset=total - 1)
            newest_task = server.message_storage.get_messages(count=1, offset=0)
            oldest, newest = await asyncio.gather(oldest_task, newest_task)
            if oldest:
                result["earliest_timestamp"] = oldest[0].timestamp
            if newest:
                result["latest_timestamp"] = newest[0].timestamp
        return result


def _content_addressed_upload_name(filename: str, content: bytes) -> str:
    safe_name = safe_attachment_filename(filename)
    path = Path(safe_name)
    digest = hashlib.sha1(content).hexdigest()[:12]
    stem = path.stem or "upload"
    return f"{stem}-{digest}{path.suffix}"
