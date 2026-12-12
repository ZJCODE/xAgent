"""Deterministic ranking of historical evidence. Never infer facts on read."""
import math
import re

from ..experience import storage_cursor


def select(rows, query, current, limit=5, preferred=None):
    ranked = []
    seen = set()
    for row in sorted(rows, key=lambda m: (m.timestamp, storage_cursor(m.metadata)), reverse=True):
        text = " ".join(row.content.casefold().split())
        if not text or text in seen:
            continue
        if query.period and not query.period[0] <= row.timestamp < query.period[1]:
            continue
        direct = [word for word in query.direct if word in text]
        related = [word for word in query.related if word in text]
        if not direct and not related and not query.period:
            continue
        seen.add(text)
        # Specific phrases outrank overlapping two-character matches.
        match = min(1, sum(min(len(word), 6) for word in direct) / 6)
        continuity = min(1, len(related) / 2)
        recency = math.exp(-max(0, current.timestamp - row.timestamp) / (90 * 86400))
        score = .55 * match + .25 * continuity + .20 * recency
        if preferred is not None and storage_cursor(row.metadata) == preferred:
            score += 1
        ranked.append((score, row))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [row for score, row in ranked[:limit]]


def excerpt(text, query, size=500):
    if len(text) <= size:
        return text
    words = query.direct + query.related
    hit = re.search("|".join(map(re.escape, words)), text, re.I) if words else None
    start = max(0, hit.start() - size // 3) if hit else 0
    return ("…" if start else "") + text[start:start+size] + ("…" if start+size < len(text) else "")
