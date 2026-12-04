"""Admin routes for workspace files."""
from __future__ import annotations

import asyncio
import hashlib
import mimetypes
from typing import TYPE_CHECKING, Callable, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile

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
from .admin_common import WORKSPACE_SEARCH_TEXT_LIMIT, WORKSPACE_TEXT_READ_LIMIT, _content_addressed_upload_name
from .models import WorkspaceWriteInput

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_workspace_routes(
    app: FastAPI,
    resolve_admin: Callable[[], "AdminService"],
    *,
    workspace_text_limit: int = WORKSPACE_TEXT_READ_LIMIT,
    workspace_search_text_limit: int = WORKSPACE_SEARCH_TEXT_LIMIT,
) -> None:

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
