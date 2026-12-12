"""Bounded mixed-language terms shared with memory projection."""
import re
from dataclasses import dataclass

from ..memory_projection import _extract_search_terms
from .sharing import same_audience


@dataclass(frozen=True)
class Plan:
    direct: tuple[str, ...]
    related: tuple[str, ...]
    year: int | None


def terms(text):
    text = text[:2000].casefold()
    words = _extract_search_terms(text)
    for run in re.findall(r"[一-鿿]{2,}", text):
        words.extend(run[i:i+2] for i in range(len(run)-1))
    return tuple(dict.fromkeys(words))[:32]


def plan(current, history):
    text = current.content or ""
    direct = terms(text)
    related = []
    if re.search(r"之前|上次|那[个件]|还记得|后来|last time|remember", text, re.I):
        for msg in reversed(history[-5:]):
            if msg != current and same_audience(current, msg):
                related.extend(terms(msg.content or ""))
    if "投资" in text or "融资" in text:
        related.extend(("创业", "融资", "合伙人", "合伙"))
    year = re.search(r"(?<!\d)(20\d\d)(?:年|\b)", text)
    return Plan(direct, tuple(dict.fromkeys(related))[:16], int(year[1]) if year else None)
