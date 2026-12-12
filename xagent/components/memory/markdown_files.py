"""Markdown file operations shared by notebook and relationship projections."""

import logging
from datetime import date
from pathlib import Path

import yaml

from xagent.core.journal_commits import atomic_write_bytes, sync_directory

logger = logging.getLogger(__name__)


def claim_paragraphs(body: str) -> list[str]:
    return [part.strip() for part in body.split("\n\n") if part.strip()]


def message_ids(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    return sorted({i for i in value if type(i) is int and i > 0})


def paragraph_citations(body: str, source: dict) -> dict[str, list[int]]:
    """Only an exact, complete paragraph can inherit a citation."""
    claims = source.get("claims")
    if not isinstance(claims, dict):
        return {}
    return {text: ids for text in claim_paragraphs(body) if (ids := message_ids(claims.get(text)))}


def read_source(value: object, body: str) -> dict:
    """Read claim evidence and retain document-level provenance from older files."""
    if not isinstance(value, dict):
        return {}
    source = {}
    raw_dates = value.get("diary", [])
    if isinstance(raw_dates, str):
        raw_dates = [raw_dates]
    dates = set()
    for item in raw_dates if isinstance(raw_dates, list) else []:
        try:
            dates.add(date.fromisoformat(str(item)).isoformat())
        except ValueError:
            continue
    if dates:
        source["diary"] = sorted(dates)

    claims = value.get("claims")
    if not isinstance(claims, dict):
        ids = message_ids(value.get("messages"))
        if ids:
            source["messages"] = ids
        return source

    paragraphs = claim_paragraphs(body)
    source["claims"] = paragraph_citations(body, value)
    legacy = message_ids(value.get("legacy_messages"))
    if legacy and any(text not in source["claims"] for text in paragraphs):
        source["legacy_messages"] = legacy
    ids = set(source.get("legacy_messages", []))
    for references in source["claims"].values():
        ids.update(references)
    source["messages"] = sorted(ids)
    return source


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
