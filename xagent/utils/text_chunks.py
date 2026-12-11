"""Split outbound chat text at readable boundaries."""

def split_text(text: str, max_chars: int = 2000) -> list[str]:
    content = str(text or "")
    if not content:
        return []
    limit = max(1, int(max_chars or 2000))
    if len(content) <= limit:
        return [content]

    chunks: list[str] = []
    remaining = content
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        break_at = _best_break(remaining, limit)
        chunks.append(remaining[:break_at].rstrip())
        remaining = remaining[break_at:].lstrip("\n")
    return [chunk for chunk in chunks if chunk]


def _best_break(text: str, limit: int) -> int:
    for marker in ("\n\n", "\n", " "):
        index = text.rfind(marker, 0, limit + 1)
        if index > 0:
            return index + (0 if marker.startswith("\n") else 1)
    return limit
