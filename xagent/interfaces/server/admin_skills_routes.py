"""Admin routes for skills management."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from fastapi import FastAPI, HTTPException, Query

from .models import SkillCreateInput, SkillStateInput, SkillWriteInput

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_skills_routes(app: FastAPI, resolve_admin: Callable[[], "AdminService"]) -> None:

    @app.get("/api/skills/info", tags=["Monitoring"])
    async def skills_info():
        server = resolve_admin()
        try:
            return server._get_skills_storage().info()
        except Exception as exc:
            server._raise_skills_http_error(exc)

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
        server = resolve_admin()
        try:
            return server._get_skills_storage().read_file(path)
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.get("/api/skills/search", tags=["Monitoring"])
    async def skills_search(
        query: str = Query(..., min_length=1, description="Search text for skill file names or file content"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        try:
            return server._get_skills_storage().search(query, limit=limit)
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.post("/api/skills/create", tags=["Monitoring"])
    async def skills_create(input_data: SkillCreateInput):
        server = resolve_admin()
        try:
            skill = server._get_skills_storage().create_skill(
                name=input_data.name.strip(),
                description=input_data.description.strip(),
                body=input_data.body,
                license=input_data.license,
                compatibility=input_data.compatibility,
                metadata=input_data.metadata,
                allowed_tools=input_data.allowed_tools,
            )
            return {"status": "ok", "skill": skill.to_dict()}
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.put("/api/skills/write", tags=["Monitoring"])
    async def skills_write(input_data: SkillWriteInput):
        server = resolve_admin()
        try:
            storage = server._get_skills_storage()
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
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.delete("/api/skills/delete", tags=["Monitoring"])
    async def skills_delete(
        path: str = Query(..., description="Relative path inside skills directory"),
        recursive: bool = Query(False, description="Allow deleting directories recursively"),
    ):
        server = resolve_admin()
        try:
            deleted = server._get_skills_storage().delete_path(path, recursive=recursive)
            return {"status": "ok", "deleted": deleted}
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.put("/api/skills/state", tags=["Monitoring"])
    async def skills_state(input_data: SkillStateInput):
        server = resolve_admin()
        try:
            skill = server._get_skills_storage().set_enabled(input_data.name, input_data.enabled)
            return {"status": "ok", "skill": skill.to_dict()}
        except Exception as exc:
            server._raise_skills_http_error(exc)

    @app.get("/api/skills/validate", tags=["Monitoring"])
    async def skills_validate(name: Optional[str] = Query(None, description="Optional skill name to validate")):
        server = resolve_admin()
        try:
            storage = server._get_skills_storage()
            if name:
                return storage.validate_skill(name)
            return storage.validate_all()
        except Exception as exc:
            server._raise_skills_http_error(exc)
