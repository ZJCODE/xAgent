"""Bounded mixed-language terms shared with memory projection."""
import re
from dataclasses import dataclass
from datetime import datetime

from ...components.message.recall_index import keywords
from ..experience import storage_cursor


@dataclass(frozen=True)
class Plan:
    direct: tuple[str, ...]
    period: tuple[float, float] | None
    statement: re.Pattern | None = None


# Narrow first-person questions only. Preserve open-ended and dated recall.
_CURRENT = (
    (r"我(?:现在|目前)?住(?:在)?哪|where do i (?:currently )?live",
     "住在 搬到 搬去 住进 live moved",
     r"^(?:我(?:现在|目前|已经|刚刚|刚)?(?:住在|搬到|搬去|住进)|i(?:'ve| have)? (?:now |just )?(?:live in|moved to) ).+"),
    (r"我叫什么|怎么称呼我|叫我什么|\b(?:my name|what should you call me)\b",
     "叫我 我叫 称呼 名字 call name",
     r"^(?:(?:以后|请|现在|还是)*(?:叫我|我叫|我的名字是|称呼我)|(?:please )?call me |my name is ).+"),
)


def prioritize_current(rows, query):
    if not query.statement:
        return rows
    statements = [row for row in rows if query.statement.match(row.content.strip())
                  and not re.search(r"[?？]|吗|是不是|如果|\b(?:if|maybe|might)\b", row.content, re.I)]
    return [max(statements, key=lambda row: (row.timestamp, storage_cursor(row.metadata)))] if statements else rows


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
    window = period(text, current.timestamp)
    if not window and not re.search(r"以前|曾经|过去|之前|used to|previously|formerly", text):
        for question, terms, statement in _CURRENT:
            if re.search(question, text):
                return Plan(keywords([terms, text]), None, re.compile(statement, re.I))
    return Plan(keywords([text]), window)
