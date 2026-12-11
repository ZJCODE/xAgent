"""Outbound text helpers for the Weixin adapter."""
from __future__ import annotations

import re
import uuid
from typing import Any

from ...utils.text_chunks import split_text as split_text


def make_client_id(prefix: str = "xagent-weixin", stable_key: str = "") -> str:
    if stable_key:
        safe_key = re.sub(r"[^A-Za-z0-9._:-]+", "-", stable_key).strip("-")[:120]
        return f"{prefix}:{safe_key}" if safe_key else f"{prefix}:{uuid.uuid4().hex}"
    return f"{prefix}:{uuid.uuid4().hex}"


def extract_text(item_list: list[dict[str, Any]]) -> str:
    for item in item_list:
        if int(item.get("type") or 0) == 1:
            text = str((item.get("text_item") or {}).get("text") or "")
            ref = item.get("ref_msg") or {}
            ref_item = ref.get("message_item") or {}
            ref_text = extract_text([ref_item]) if isinstance(ref_item, dict) and ref_item else ""
            title = str(ref.get("title") or "").strip()
            if title or ref_text:
                parts = [part for part in (title, ref_text) if part]
                return f"[quote: {' | '.join(parts)}]\n{text}".strip()
            return text
    for item in item_list:
        if int(item.get("type") or 0) == 3:
            voice_text = str((item.get("voice_item") or {}).get("text") or "")
            if voice_text:
                return voice_text
    return ""
