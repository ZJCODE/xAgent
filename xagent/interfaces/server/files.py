"""Safe rooted filesystem helpers for the HTTP workspace API."""

from __future__ import annotations

from collections.abc import Iterator
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from ...utils.file_metadata import file_metadata, safe_child, search_files
from ...utils.image_utils import workspace_blob_url


class FileTree:
    """Read a rooted workspace tree or the Markdown-only memory view."""

    def __init__(self, root: Path, *, memory: bool = False):
        self.root = root
        self.memory = memory

    def _children(self, directory: Path) -> Iterator[tuple[Path, Path]]:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    child = Path(entry.path)
                    path = safe_child(child, self.root)
                    if path is not None:
                        yield child, path
        except OSError:
            return

    def directory_children(self, path: Path, depth: int | None) -> dict:
        if depth is None or depth > 1:
            children = self.scan(path, None if depth is None else depth - 1)
            return {"children": children, "has_children": bool(children)}
        for child, target in self._children(path):
            if (not self.memory or (target.is_dir() and not child.is_symlink())
                    or (target.suffix == ".md" and target.is_file())):
                return {"has_children": True}
        return {"has_children": False, "children": []}

    def scan(self, directory: Path, depth: int | None) -> list[dict]:
        entries = []
        for child, path in list(self._children(directory)):
            try:
                if self.memory:
                    item = {"name": path.name, "path": str(path.relative_to(self.root))}
                    if path.is_dir():
                        item["type"] = "dir"
                    elif path.suffix == ".md" and path.is_file():
                        stat = path.stat()
                        item.update(type="file", size=stat.st_size, modified=stat.st_mtime)
                    else:
                        continue
                else:
                    item = file_metadata(path, root=self.root, probe_binary=False)
            except OSError:
                continue
            if item["type"] == "dir":
                if child.is_symlink():
                    item.update(has_children=False, children=[])
                else:
                    item.update(self.directory_children(path, depth))
            entries.append(item)
        return sorted(entries, key=lambda item: (item["type"] != "dir", item["name"].lower()))


class WorkspaceFileService:
    """Expose safe read/write/search operations rooted at one workspace directory."""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, relative_path: str = "") -> Path:
        requested = (self.root / (relative_path or "")).expanduser().resolve()
        if not requested.is_relative_to(self.root):
            raise HTTPException(status_code=403, detail="Access denied")
        return requested

    def resolve_upload_path(self, raw_target: str, filename: str) -> Path:
        target_is_directory = raw_target.endswith("/")
        target_relative = raw_target.strip("/")
        if not target_relative:
            return self.resolve_path(filename)

        target = self.resolve_path(target_relative)
        requested = target / filename if target_is_directory or target.is_dir() else target
        requested = requested.resolve()
        if not requested.is_relative_to(self.root):
            raise HTTPException(status_code=403, detail="Access denied")
        return requested

    def metadata(self, path: Path, *, probe_binary: bool = True) -> Dict[str, Any]:
        return file_metadata(path, root=self.root, probe_binary=probe_binary)

    def list_tree(self, relative_path: str = "", *, max_depth: Optional[int] = None) -> List[Dict[str, Any]]:
        normalized = (relative_path or "").strip("/")
        target = self.resolve_path(normalized)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Directory not found")
        if not target.is_dir():
            raise HTTPException(status_code=400, detail="Path is not a directory")
        return self.scan_tree(target, max_depth=max_depth)

    def scan_tree(
        self,
        directory: Optional[Path] = None,
        *,
        max_depth: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return FileTree(self.root).scan(directory or self.root, max_depth)

    def read(self, relative_path: str, *, text_limit: int) -> Dict[str, Any]:
        requested = self.resolve_path(relative_path)
        if not requested.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        metadata = self.metadata(requested)
        if metadata["binary"]:
            return {**metadata, "content": "", "text": False, "blob_url": workspace_blob_url(relative_path)}

        content = self._read_text_file(requested, text_limit)
        return {**metadata, "content": content, "text": True, "blob_url": workspace_blob_url(relative_path)}

    def search(self, query: str, *, limit: int, text_limit: int) -> List[Dict[str, Any]]:
        return search_files(
            sorted(self.root.rglob("*")), self.root, query, limit=limit,
            text_limit=text_limit, describe=self.metadata,
        )

    def write_text(self, relative_path: str, *, content: str, create_parents: bool) -> Dict[str, Any]:
        requested = self.resolve_path(relative_path)
        if requested.exists() and requested.is_dir():
            raise HTTPException(status_code=400, detail="Path is a directory")
        if create_parents:
            requested.parent.mkdir(parents=True, exist_ok=True)
        elif not requested.parent.is_dir():
            raise HTTPException(status_code=404, detail="Parent directory not found")
        requested.write_text(content, encoding="utf-8")
        return self.metadata(requested)

    def delete(self, relative_path: str, *, recursive: bool) -> Dict[str, Any]:
        requested = self.resolve_path(relative_path)
        if requested == self.root:
            raise HTTPException(status_code=400, detail="Cannot delete workspace root")
        if not requested.exists():
            raise HTTPException(status_code=404, detail="Path not found")

        metadata = self.metadata(requested)
        if requested.is_dir():
            if recursive:
                shutil.rmtree(requested)
            else:
                requested.rmdir()
        else:
            requested.unlink()
        return metadata

    @staticmethod
    def _read_text_file(path: Path, limit: int) -> str:
        if path.stat().st_size > limit:
            raise HTTPException(status_code=413, detail="File is too large to read as text")
        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=415, detail="File is not UTF-8 text") from exc
