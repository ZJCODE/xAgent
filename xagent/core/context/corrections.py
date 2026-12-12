"""Conservative first-person updates. Never rewrite source records."""
import re

from ..experience import storage_cursor

# Match standalone statements only. A question, a travel plan, or a quote
# about someone else must never replace the speaker's last statement.
_RULES = {
    "residence": (
        r"(?:我(?:现在|已经|目前)?(?:居住在|住在|搬到|搬到了|搬去)|"
        r"i (?:now live in|live in|moved to|have moved to) )",
        ("住在", "居住", "搬到", "搬去", "live", "moved"),
        r"住哪|住在|居住|搬到|搬去|where do i live|moved to|my home",
    ),
    "address_name": (
        r"(?:(?:以后|请|以后请)?叫我|(?:please )?call me )",
        ("叫我", "call"),
        r"叫我|称呼|怎么叫|call me|my name",
    ),
}
_VALUE = r"(?:[一-鿿]{1,12}|[a-z]+(?:[ '-][a-z]+){0,3})"


def topic(text):
    return next((key for key, (_, _, pattern) in _RULES.items() if re.search(pattern, text, re.I)), None)


def expansion(text):
    key = topic(text)
    return _RULES[key][1] if key else ()


def statement(text, key):
    text = text.strip().rstrip("。.!！").strip()
    if re.search(r"吗|呢|哪|什么|谁|怎么|如果|假如|或者|的时候|\b(?:if|or|when|where|what|who|not|next|soon)\b", text, re.I):
        return False
    return bool(re.fullmatch(_RULES[key][0] + _VALUE + "了?", text, re.I))


def resolve(candidates, recent, current, query):
    key = topic(current.content or "")
    if not key or query.period or re.search(r"曾经|以前|之前|原来|过去|used to|previous", current.content, re.I):
        return candidates, None, 0
    claims = [row for row in [*candidates, *recent, current] if statement(row.content or "", key)]
    if not claims:
        return candidates, None, 0
    latest = max(claims, key=lambda m: (m.timestamp, storage_cursor(m.metadata) or 0))
    winner = storage_cursor(latest.metadata)
    kept = [m for m in candidates if storage_cursor(m.metadata) == winner or not statement(m.content, key)]
    return kept, winner, len(candidates) - len(kept)
