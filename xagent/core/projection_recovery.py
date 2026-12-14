"""Bounded repair of rejected projections. Drafts never enter recall directly."""
from __future__ import annotations

import hashlib
import json
import time

import jsonschema

from ..utils.credentials import redact_credentials
from .journal import JournalLLMService


def fingerprint(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def draft_text(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = redact_credentials(text)
    return text if len(text) <= 24000 else text[:23988] + " [truncated]"


def salvage(text):
    """Accept only independently schema-valid siblings. Never extract actions from prose."""
    try:
        obj = json.loads(JournalLLMService._strip_code_fence(text))
    except (ValueError, RecursionError):
        return {}
    if not isinstance(obj, dict) or set(obj) - {"relationships", "notes"}:
        return {}
    schema = JournalLLMService._build_projection_response_format()["json_schema"]["schema"]["properties"]
    notes = obj.get("notes")
    cards = obj.get("relationships")
    note = jsonschema.Draft202012Validator(schema["notes"]["items"])
    card = jsonschema.Draft202012Validator(schema["relationships"]["additionalProperties"])
    return {
        "notes": [n for n in notes if note.is_valid(n)] if isinstance(notes, list) else [],
        "relationships": {k: v for k, v in cards.items() if card.is_valid(v)} if isinstance(cards, dict) else {},
    }


def include_valid(changes, accepted):
    """Revalidate accepted siblings omitted from a targeted correction."""
    cards, notes = changes.get("relationships", {}), changes.get("notes", [])
    if not isinstance(cards, dict) or not isinstance(notes, list):
        return changes

    def key(n):
        return n.get("id") or n.get("title")

    repaired = [key(n) for n in notes if isinstance(n, dict)]
    return {**changes, "relationships": {**accepted["relationships"], **cards},
            "notes": notes + [n for n in accepted["notes"] if key(n) not in repaired]}


def defer(state, start, end, records, reason, draft, retry):
    if retry is None:
        retry = {"start": start, "end": end, "fingerprint": fingerprint(records),
                 "retry_at": time.time() + 300}
        state.setdefault("deferred", []).append(retry)
    else:
        retry["retry_at"] = None
    retry.update(reason=redact_credentials(reason)[:500], draft=draft_text(draft))


def validate_queue(items, cursor):
    """Malformed state must never select an arbitrary message range for replay."""
    if not isinstance(items, list):
        raise ValueError("Invalid deferred projection queue")
    for item in items:
        if not (isinstance(item, dict)
                and type(item.get("start")) is int and type(item.get("end")) is int
                and 0 <= item["start"] < item["end"] <= cursor
                and isinstance(item.get("fingerprint"), str)
                and isinstance(item.get("reason"), str) and isinstance(item.get("draft"), str)
                and (item.get("retry_at") is None or type(item["retry_at"]) in (float, int))):
            raise ValueError("Invalid deferred projection entry")
        item.setdefault("retry_at", None)


def review_repairs(root, show=None, resolve=None):
    """Operator-only access. Reviewing a draft never authorizes a write to a card."""
    from ..utils.file_lock import acquire_file_lock, release_file_lock
    from .journal_commits import atomic_write_bytes, read_bytes

    path = root / ".memory_projection.json"
    lock = acquire_file_lock(root / ".journal_maintenance.lock") if resolve is not None else None
    try:
        raw = read_bytes(path)
        state = json.loads(raw) if raw else {}
        queue = state.get("deferred", [])
        cursor = (state.get("pending") or {}).get("cursor", state.get("cursor")) or 0
        validate_queue(queue, cursor)
        if show is None and resolve is None:
            return [{"start_exclusive": r["start"], "end_inclusive": r["end"],
                     "retry_at": r["retry_at"] if r["end"] == cursor else None} for r in queue]
        end = show if show is not None else resolve
        item = next((r for r in queue if r["end"] == end), None)
        if item is None:
            raise ValueError("Unknown ending cursor")
        if show is not None:
            return item if item["end"] == cursor else {**item, "retry_at": None}
        archive = root / ".projection-reviewed" / f"{end}.json"
        atomic_write_bytes(archive, json.dumps(item, ensure_ascii=False).encode())
        queue.remove(item)
        atomic_write_bytes(path, json.dumps(state, ensure_ascii=False, indent=2).encode(), expected=raw)
        return {"archived": end}
    finally:
        if lock is not None:
            release_file_lock(lock)
