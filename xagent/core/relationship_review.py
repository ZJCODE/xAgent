"""Bound the length of a private portrait without cutting sentences or erasing it."""
from __future__ import annotations

import logging
import re

from ..components.memory.markdown_files import claim_paragraphs
from .config import AgentConfig

logger = logging.getLogger(__name__)


def is_portrait(body: object) -> bool:
    """Reject model sentinels and serialized metadata before replacing a portrait."""
    if not isinstance(body, str) or not body.strip():
        return False
    text = body.strip()
    return (text not in {"<NO_ENTRY>", "null"} and not text.startswith(("---", "```", "{", "["))
            and not re.search(r"(?m)^\s*(?:-\s*)?(?:claims|messages|legacy_source|source|id):", text))


def needs_review(body: str) -> bool:
    return (len(body) > AgentConfig.RELATIONSHIP_REVIEW_CHARS
            or len(claim_paragraphs(body)) > AgentConfig.RELATIONSHIP_REVIEW_PARAGRAPHS)


async def review_relationship(llm, body: str) -> str:
    correction = ""
    for _ in range(2):
        result = await llm.review_relationship(body, correction=correction)
        if is_portrait(result) and not needs_review(result.strip()):
            return result.strip()
        correction = "Return a nonempty portrait within the requested limits, without markup or JSON."
    if len(body) > AgentConfig.RELATIONSHIP_MAX_CHARS:
        # Preserve the projection cursor for the next maintenance pass.
        raise ValueError("Relationship review failed above the hard limit.")
    logger.warning("Keeping the validated portrait after failed review")
    return body
