"""Shared file descriptions for workspace and skill browsers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import mimetypes
from pathlib import Path
from typing import Any

from .text_file import is_binary_file


def file_metadata(path: Path, *, root: Path, probe_binary: bool = True) -> dict[str, Any]:
    """Describe an already-validated path relative to its storage root."""
    resolved = path.resolve()
    stat = resolved.stat()
    is_dir = resolved.is_dir()
    mime_type, _ = mimetypes.guess_type(resolved.name)
    metadata: dict[str, Any] = {
        "name": resolved.name,
        "path": str(resolved.relative_to(root)),
        "type": "dir" if is_dir else "file",
        "size": stat.st_size,
        "modified": stat.st_mtime,
        "mime_type": mime_type or "application/octet-stream",
    }
    if probe_binary:
        metadata["binary"] = False if is_dir else is_binary_file(resolved)
    return metadata


def safe_child(path: Path, root: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_relative_to(root) else None


def search_files(
    candidates: Iterable[Path], root: Path, query: str, *, limit: int,
    describe: Callable[[Path], dict], text_limit: int | None = None,
    exclude: Callable[[Path], bool] | None = None, match_empty_content: bool = True,
) -> list[dict]:
    """Search names and UTF-8 content in caller-defined order. A text limit enables binary probing."""
    needle = query.strip().lower()
    results = []
    if limit <= 0:
        return results
    for candidate in candidates:
        path = safe_child(candidate, root)
        if path is None or not path.is_file() or (exclude and exclude(path)):
            continue
        matches = []
        snippet = ""
        if needle in path.name.lower() or needle in str(path.relative_to(root)).lower():
            matches.append("filename")
        if text_limit is None or (not is_binary_file(path) and path.stat().st_size <= text_limit):
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                content = ""
            index = content.lower().find(needle)
            if index != -1 and (content or match_empty_content):
                matches.append("content")
                snippet = content[max(0, index - 80):index + len(query) + 120].replace("\n", " ").strip()
        if matches:
            results.append({**describe(path), "matched_in": matches, "snippet": snippet})
            if len(results) >= limit:
                break
    return results
