"""Admin routes for agent identity and configuration."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict

import yaml as pyyaml
import httpx
from fastapi import Body, FastAPI, HTTPException

from ...interfaces.cli.config_editor import (
    apply_agent_edit_setup,
    build_agent_edit_setup_schema,
    load_config,
    validate_config,
    write_config,
)
from .admin_common import _mask_sensitive_fields, _unmask_sensitive_fields
from .models import ConfigInput, IdentityInput

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_agent_routes(
    app: FastAPI,
    resolve_admin: Callable[[], "AdminService"],
    *,
    notify_config_written: Callable[[], None],
) -> None:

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
                "generate_image": "generate_image" in tool_names,
            },
            "identity": identity,
            "identity_file": server.identity_path.name if hasattr(server, "identity_path") else "identity.md",
            "identity_path": identity_path_value,
            "identity_editable": identity_editable,
            "system_prompt": identity,
        }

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
        notify_config_written()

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
        notify_config_written()
        return result

    def _safe_memory_child(child: Path, memory_dir: Path) -> Optional[Path]:
        try:
            resolved = child.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(memory_dir):
            return None
        return resolved

    def _memory_dir_has_entries(directory: Path, memory_dir: Path) -> bool:
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    child = Path(entry.path)
                    resolved = _safe_memory_child(child, memory_dir)
                    if resolved is None:
                        continue
                    if resolved.is_dir() and not child.is_symlink():
                        return True
                    if resolved.is_file() and resolved.suffix == ".md":
                        return True
        except (OSError, PermissionError):
            return False
        return False

    def _scan_memory_dir(
        directory: Path,
        rel_root: Path,
        *,
        max_depth: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        try:
            with os.scandir(directory) as it:
                raw_entries = list(it)
        except (OSError, PermissionError):
            return entries

        for dir_entry in raw_entries:
            child = Path(dir_entry.path)
            resolved = _safe_memory_child(child, rel_root)
            if resolved is None:
                continue
            rel = str(resolved.relative_to(rel_root))
            if resolved.is_dir():
                item: Dict[str, Any] = {
                    "name": resolved.name,
                    "path": rel,
                    "type": "dir",
                }
                if child.is_symlink():
                    item["has_children"] = False
                    item["children"] = []
                elif max_depth is None or max_depth > 1:
                    next_depth = None if max_depth is None else max_depth - 1
                    children = _scan_memory_dir(resolved, rel_root, max_depth=next_depth)
                    item["children"] = children
                    item["has_children"] = bool(children)
                else:
                    has_children = _memory_dir_has_entries(resolved, rel_root)
                    item["has_children"] = has_children
                    if not has_children:
                        item["children"] = []
                entries.append(item)
            elif resolved.is_file() and resolved.suffix == ".md":
                try:
                    stat = resolved.stat()
                except OSError:
                    continue
                entries.append({
                    "name": resolved.name,
                    "path": rel,
                    "type": "file",
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                })

        entries.sort(key=lambda item: (item["type"] != "dir", item["name"].lower()))
        return entries
