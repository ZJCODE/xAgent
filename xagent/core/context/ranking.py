import re


def excerpt(text, query, size=500):
    if len(text) <= size:
        return text
    words = query.direct
    hit = re.search("|".join(map(re.escape, words)), text, re.I) if words else None
    start = max(0, hit.start() - size // 3) if hit else 0
    return ("…" if start else "") + text[start:start+size] + ("…" if start+size < len(text) else "")
