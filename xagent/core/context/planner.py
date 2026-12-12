"""Bounded mixed-language terms shared with memory projection."""
import re
from dataclasses import dataclass
from datetime import datetime

from ..memory_projection import _extract_search_terms
from .sharing import same_audience
from .corrections import expansion


@dataclass(frozen=True)
class Plan:
    direct: tuple[str, ...]
    related: tuple[str, ...]
    period: tuple[float, float] | None


def period(text, timestamp):
    now = datetime.fromtimestamp(timestamp)
    match = re.search(r"(?<!\d)(20\d\d)(?:年|\b)", text)
    year = int(match[1]) if match else now.year
    month = None
    if "去年" in text:
        year -= 1
    elif "上个月" in text or "上月" in text:
        year -= int(now.month == 1)
        month = now.month - 1 or 12
    elif not match and "今年" not in text:
        return None
    explicit = re.search(r"(?<!\d)(1[0-2]|0?[1-9])月", text)
    if explicit:
        month = int(explicit[1])
    start = datetime(year, month or 1, 1)
    end = datetime(year + 1, 1, 1) if month in (None, 12) else datetime(year, month + 1, 1)
    return start.timestamp(), end.timestamp()


def terms(text):
    text = text[:2000].casefold()
    words = _extract_search_terms(text)
    for run in re.findall(r"[一-鿿]{2,}", text):
        words.extend(run[i:i+2] for i in range(len(run)-1))
    return tuple(dict.fromkeys(words))[:32]


def plan(current, history):
    text = current.content or ""
    direct = terms(text)
    related = list(expansion(text))
    if re.search(r"之前|上次|那[个件]|还记得|后来|last time|remember", text, re.I):
        for msg in reversed(history[-5:]):
            if msg != current and same_audience(current, msg):
                related.extend(terms(msg.content or ""))
    if "投资" in text or "融资" in text:
        related.extend(("创业", "融资", "合伙人", "合伙"))
    return Plan(direct, tuple(dict.fromkeys(related))[:16], period(text, current.timestamp))
