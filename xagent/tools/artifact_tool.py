"""Workspace artifact attachment tool."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from xagent.schemas.attachment import workspace_attachment_from_path
from xagent.utils.image_utils import resolve_workspace_file_path
from xagent.utils.tool_decorator import function_tool


ARTIFACT_ATTACHMENT_TYPE = "artifact_attachment"


def create_send_file_tool(*, workspace_dir: str):
    """Create a tool that registers a workspace file for user delivery."""
    workspace_root = Path(workspace_dir).expanduser().resolve()

    @function_tool(
        name="send_file",
        description="Send a workspace file to the current conversation.",
        param_descriptions={
            "path": "Workspace path (relative or absolute) or workspace blob URL.",
            "caption": "Optional caption.",
        },
    )
    async def send_file(path: str, caption: Optional[str] = None) -> dict:
        resolved_path = resolve_workspace_file_path(path, workspace_root)
        if resolved_path is None:
            return _artifact_error("Artifact path must stay inside the workspace")
        if not resolved_path.exists():
            return _artifact_error("Artifact path does not exist")
        if resolved_path.is_dir():
            return _artifact_error("Artifact path must point to a file, not a directory")
        if not resolved_path.is_file():
            return _artifact_error("Artifact path must point to a regular file")

        artifact = workspace_attachment_from_path(
            resolved_path,
            workspace_root,
            caption=str(caption or "").strip(),
        )
        return {
            "status": "ok",
            "type": ARTIFACT_ATTACHMENT_TYPE,
            "artifact": artifact,
        }

    return send_file


# Keep existing Python imports working without advertising a second tool.
create_attach_artifact_tool = create_send_file_tool


def is_artifact_attachment_result(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and result.get("status") == "ok"
        and result.get("type") == ARTIFACT_ATTACHMENT_TYPE
        and isinstance(result.get("artifact"), dict)
        and bool(result["artifact"].get("path") or result["artifact"].get("blob_url"))
    )


def artifact_attachment_description(tool_name: str, result: dict) -> str:
    artifact = result.get("artifact") or {}
    path = str(artifact.get("path") or "").strip()
    caption = str(artifact.get("caption") or "").strip()
    description = f"[Artifact attached by tool `{tool_name}` for delivery to the current recipient."
    if path:
        description += f" Saved path: {path}."
    if caption:
        description += f" Caption: {caption}."
    return description + "]"


def artifact_attachments(result: dict) -> list[dict]:
    artifact = result.get("artifact")
    return [dict(artifact)] if isinstance(artifact, dict) else []


def _artifact_error(message: str) -> dict:
    return {
        "status": "error",
        "type": ARTIFACT_ATTACHMENT_TYPE,
        "message": message,
    }
