"""Aggregate timings only. Never log prompt text, identifiers or queries."""
import logging
from time import perf_counter

logger = logging.getLogger(__name__)


def record(start, **counts):
    logger.debug("context build_ms=%.2f metrics=%s", (perf_counter() - start) * 1000, counts)
