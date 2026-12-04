"""Admin routes for memory browsing."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_memory_routes(app: FastAPI, resolve_admin: Callable[[], "AdminService"]) -> None:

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
                return _scan_memory_dir(target, memory_dir, max_depth=depth)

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
                if depth is None or depth > 1:
                    next_depth = None if depth is None else depth - 1
                    children = _scan_memory_dir(resolved_scope, memory_dir, max_depth=next_depth)
                    item["children"] = children
                    item["has_children"] = bool(children)
                else:
                    has_children = _memory_dir_has_entries(resolved_scope, memory_dir)
                    item["has_children"] = has_children
                    if not has_children:
                        item["children"] = []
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
            return {
                "name": requested.name,
                "path": str(requested.relative_to(memory_dir)),
                "content": content,
                "modified": requested.stat().st_mtime,
            }

        return await asyncio.to_thread(_read_memory_file)

    @app.get("/api/memory/search", tags=["Monitoring"])
    async def memory_search(
        query: str = Query(..., min_length=1, description="Search text for memory file names or file content"),
        limit: int = Query(50, ge=1, le=200, description="Maximum number of results to return"),
    ):
        server = resolve_admin()
        memory_dir = server._get_memory_root().resolve()

        def _search_memory_files() -> List[Dict[str, Any]]:
            needle = query.strip().lower()
            results: List[Dict[str, Any]] = []
            memory_files: List[Path] = []
            for scope_root in server._memory_scope_roots(memory_dir):
                if scope_root.is_dir():
                    memory_files.extend(sorted(scope_root.rglob("*.md")))

            for file_path in memory_files:
                if len(results) >= limit:
                    break
                resolved = _safe_memory_child(file_path, memory_dir)
                if resolved is None or not resolved.is_file():
                    continue
                relative_path = str(resolved.relative_to(memory_dir))
                file_name = resolved.name
                match_kind: List[str] = []
                snippet = ""

                if needle in file_name.lower() or needle in relative_path.lower():
                    match_kind.append("filename")

                try:
                    content = resolved.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    content = ""

                if content:
                    lower_content = content.lower()
                    content_index = lower_content.find(needle)
                    if content_index != -1:
                        match_kind.append("content")
                        start = max(0, content_index - 80)
                        end = min(len(content), content_index + len(query) + 120)
                        snippet = content[start:end].replace("\n", " ").strip()

                if match_kind:
                    results.append({
                        "path": relative_path,
                        "name": file_name,
                        "matched_in": match_kind,
                        "snippet": snippet,
                        "modified": resolved.stat().st_mtime,
                    })
            return results

        results = await asyncio.to_thread(_search_memory_files)
        return {
            "query": query,
            "results": results,
        }
