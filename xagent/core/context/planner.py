"""Bounded mixed-language terms shared with memory projection."""
import re
from dataclasses import dataclass
from datetime import datetime

from ...components.message.recall_index import keywords


@dataclass(frozen=True)
class Plan:
    direct: tuple[str, ...]
    period: tuple[float, float] | None


def period(text, timestamp):
    now = datetime.fromtimestamp(timestamp)
    match = re.search(r"(?<!\d)(20\d\d)(?:年|\b)", text)
    year = int(match[1]) if match else now.year
    month = None
    if "去年" in text or "last year" in text:
        year -= 1
    elif "上个月" in text or "上月" in text or "last month" in text:
        year -= int(now.month == 1)
        month = now.month - 1 or 12
    elif not match and "今年" not in text and "this year" not in text:
        return None
    explicit = re.search(r"(?<!\d)(1[0-2]|0?[1-9])月", text)
    if explicit:
        month = int(explicit[1])
    start = datetime(year, month or 1, 1)
    end = datetime(year + 1, 1, 1) if month in (None, 12) else datetime(year, month + 1, 1)
    return start.timestamp(), end.timestamp()


def plan(current):
    text = (current.content or "")[:2000].casefold()
    return Plan(keywords([text]), period(text, current.timestamp))
