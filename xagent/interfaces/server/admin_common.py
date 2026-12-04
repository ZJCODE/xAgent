"""Shared helpers for admin HTTP routes."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict
from zoneinfo import ZoneInfo

from ...core.runtime import resolve_scheduled_task_run_at
from ...schemas.attachment import safe_attachment_filename

SENSITIVE_FIELD_SUFFIXES = {"api_key", "secret_key", "app_secret"}
MASK_SENTINEL = "****"

WORKSPACE_TEXT_READ_LIMIT = 1_000_000
WORKSPACE_SEARCH_TEXT_LIMIT = 2_000_000


def _resolve_task_schedule(input_data: Any):
    recurrence = input_data.recurrence
    interval_fields = (
        input_data.interval_seconds is not None
        or input_data.duration_seconds is not None
        or input_data.start_at is not None
        or input_data.end_at is not None
    )
    if recurrence is not None and interval_fields:
        raise ValueError("recurrence cannot be combined with interval schedule fields")
    if recurrence is None and interval_fields:
        if input_data.interval_seconds is None:
            raise ValueError("interval_seconds is required for interval tasks")
        if input_data.duration_seconds is None and input_data.end_at is None:
            raise ValueError("interval tasks require a user-provided duration_seconds or end_at")
        interval_rule: Dict[str, Any] = {
            "kind": "interval",
            "every_seconds": input_data.interval_seconds,
        }
        if input_data.start_at is not None:
            interval_rule["start_at"] = input_data.start_at
        if input_data.duration_seconds is not None:
            interval_rule["duration_seconds"] = input_data.duration_seconds
        if input_data.end_at is not None:
            interval_rule["end_at"] = input_data.end_at
        recurrence = [interval_rule]
    from ...core.runtime.task_store import system_timezone, validate_timezone

    local_now = datetime.now(
        ZoneInfo(validate_timezone(getattr(input_data, "timezone", None) or system_timezone()))
    ).replace(tzinfo=None)
    return resolve_scheduled_task_run_at(
        now=local_now,
        timezone_name=getattr(input_data, "timezone", None),
        run_at=input_data.run_at,
        delay_seconds=input_data.delay_seconds,
        recurrence=recurrence,
    )


def _task_matches_query(view: dict[str, Any], query: str) -> bool:
    needle = query.strip().lower()
    if not needle:
        return True
    return needle in json.dumps(view, ensure_ascii=False, sort_keys=True, default=str).lower()


def _mask_sensitive_fields(data: dict) -> dict:
    """Return a deep copy with sensitive values replaced by MASK_SENTINEL."""
    masked: dict = {}
    for key, value in data.items():
        if key in SENSITIVE_FIELD_SUFFIXES and isinstance(value, str) and value:
            masked[key] = MASK_SENTINEL
        elif isinstance(value, dict):
            masked[key] = _mask_sensitive_fields(value)
        else:
            masked[key] = value
    return masked


def _unmask_sensitive_fields(new_data: dict, current_data: dict) -> None:
    """Restore MASK_SENTINEL values from current_data in-place."""
    for key in list(new_data.keys()):
        if key in SENSITIVE_FIELD_SUFFIXES and new_data.get(key) == MASK_SENTINEL:
            if isinstance(current_data, dict):
                current_value = current_data.get(key)
                if current_value:
                    new_data[key] = current_value
    for key in new_data:
        if isinstance(new_data[key], dict) and isinstance(current_data.get(key), dict):
            _unmask_sensitive_fields(new_data[key], current_data[key])



def _content_addressed_upload_name(filename: str, content: bytes) -> str:
    safe_name = safe_attachment_filename(filename)
    path = Path(safe_name)
    digest = hashlib.sha1(content).hexdigest()[:12]
    stem = path.stem or "upload"
    return f"{stem}-{digest}{path.suffix}"
