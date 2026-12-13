"""Calendar selection and bounded, newest-first diary browsing."""
from __future__ import annotations

import calendar
import heapq
from hashlib import blake2s
import re
from datetime import date, timedelta

from ...utils.credentials import redact_credentials
from ...utils.search_terms import score_text

PERIODS = ("daily", "weekly", "monthly", "yearly")
_ENTRY = re.compile(r"(?m)(?=^## (?:\d{4}-\d\d-\d\d )?\d\d:\d\d\s*$)")


def bounds(value):
    """Inclusive local dates. A month or year expands to its calendar boundaries."""
    if re.fullmatch(r"\d{4}", value):
        return date(int(value), 1, 1), date(int(value), 12, 31)
    if re.fullmatch(r"\d{4}-\d\d", value):
        first = date.fromisoformat(value + "-01")
        return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        raise ValueError("Use YYYY, YYYY-MM or YYYY-MM-DD.")
    day = date.fromisoformat(value)
    return day, day


def selection(value):
    if not value:
        return date.min, date.max
    if not isinstance(value, str):
        raise ValueError("Expected a calendar date or range.")
    start, sep, end = value.partition(" to ")
    lower = bounds(start.strip())[0]
    upper = bounds((end if sep else start).strip())[1]
    if lower > upper:
        raise ValueError("Reversed date range.")
    return lower, upper


def period_for(ref):
    ref = ref.strip()
    if ref == "recent":
        return "daily", date.min, date.max
    if re.fullmatch(r"\d{4}-W\d{2}", ref):
        start = date.fromisocalendar(int(ref[:4]), int(ref[-2:]), 1)
        return "weekly", start, start + timedelta(days=6)
    start, end = selection(ref)
    kind = "daily" if " to " in ref else {4: "yearly", 7: "monthly", 10: "daily"}[len(ref)]
    return kind, start, end


def pages(memory, period, lower, upper):
    """Only read calendar files under their own period root, never follow aliases."""
    root = memory.root.resolve()
    files = []
    for kind in PERIODS if period == "all" else (period,):
        for path in (root / kind).rglob("*.md"):
            first, sep, last = path.stem.partition("_to_")
            if bool(sep) != (kind == "weekly") or len(first) != {
                "daily": 10, "weekly": 10, "monthly": 7, "yearly": 4,
            }[kind]:
                continue
            try:
                begin, finish = bounds(first)
                if sep:
                    finish = date.fromisoformat(last)
                    if begin.weekday() or (finish - begin).days != 6:
                        continue
                if begin > upper or finish < lower or finish < begin:
                    continue
                if not path.is_file() or path.resolve() != path:
                    continue
            except (ValueError, OSError, RuntimeError):
                continue
            files.append((begin, kind, path))
    for begin, kind, path in sorted(files, reverse=True):
        body = memory._read_text_sync(path).strip()
        if body:
            key = begin.strftime("%G-W%V") if kind == "weekly" else path.stem
            yield begin, "diary:" + key, redact_credentials(body)


def chunks(body, size):
    """Keep entries together whenever possible, including on old multi-entry pages."""
    part = ""
    for entry in _ENTRY.split(body):
        if len(part) + len(entry) > size and part:
            yield part
            part = ""
        while len(entry) > size:
            yield entry[:size]
            entry = entry[size:]
        part += entry
    if part:
        yield part


def _passages(body, ref):
    entries = [part.strip() for part in _ENTRY.split(body) if part.strip() and part.strip() != "---"]
    for entry in entries:
        digest = blake2s(entry.encode(), digest_size=8).hexdigest()
        yield ref + "#" + digest, entry


def quoted_paragraph(memory, day, quote):
    path = memory.daily_path(day)
    try:
        if not path.is_file() or path.resolve() != memory.root.resolve() / path.relative_to(memory.root):
            return None
        body = redact_credentials(memory._read_text_sync(path))
    except (OSError, RuntimeError):
        return None
    if quote in body:
        for paragraph in re.split(r"\n\s*\n", body):
            if quote in paragraph and len(paragraph) <= 1000:
                return paragraph
    return None


def browse(memory, key, cursor, limit, budget):
    calendar, sep, fragment = key.partition("#")
    period, lower, upper = period_for(calendar)
    if sep and (not re.fullmatch("[0-9a-f]{16}", fragment) or calendar == "recent" or " to " in calendar):
        raise ValueError("Invalid diary reference.")

    def parts():
        for _, ref, body in pages(memory, period, lower, upper):
            if sep:
                ref = "diary:" + key
                body = next((text for name, text in _passages(body, "diary:" + calendar) if name == ref), "")
            for index, part in enumerate(chunks(body, 4800), 1):
                yield {"ref": ref, "part": index, "text": part}

    result = []
    for index, item in enumerate(parts()):
        if index < cursor:
            continue
        if len(result) >= limit or len(item["text"]) > budget:
            return result, index
        result.append(item)
        budget -= len(item["text"])
    return result, None


def search(memory, lower, upper, terms, count):
    """Rank passages independently. A ref for one passage must never drift after an edit."""
    def hits():
        period = "all" if lower == date.min and upper == date.max else "daily"
        for day, ref, body in pages(memory, period, lower, upper):
            if not terms:
                yield 0, day, 0, ref, body
                continue
            for i, (name, text) in enumerate(_passages(body, ref)):
                score = score_text(text, terms)
                if score:
                    yield score, day, i, name, text

    return heapq.nlargest(count, hits())
