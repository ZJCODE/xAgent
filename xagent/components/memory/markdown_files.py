"""Markdown file operations shared by notebook and relationship projections."""

import logging
from pathlib import Path

import yaml

from xagent.core.journal_commits import atomic_write_bytes, sync_directory

logger = logging.getLogger(__name__)


def split_frontmatter(text: str, kind: str) -> tuple[dict, str]:
    lines = str(text or "").splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, str(text or "").strip()
    closing_index = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            closing_index = index
            break
    if closing_index is None:
        return {}, str(text or "").strip()
    raw = "".join(lines[1:closing_index])
    body = "".join(lines[closing_index + 1:]).strip()
    try:
        loaded = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        logger.warning("%s frontmatter is not valid YAML, falling back to body only: %s", kind, exc)
        return {}, body
    return (loaded if isinstance(loaded, dict) else {}), body


def write_markdown(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def delete_markdown(path: Path) -> None:
    if path.exists():
        path.unlink()
        sync_directory(path.parent)
