"""Per-Agent, bounded and content-free initial context diagnostics."""
import logging
from contextvars import ContextVar
from time import perf_counter, time

logger = logging.getLogger(__name__)
_active = ContextVar("xagent_usage", default=None)


def record(start, target=None, **counts):
    metrics = dict(counts, at=int(time() * 1000), build_ms=round((perf_counter() - start) * 1000, 2))
    if target is not None:
        target.update(metrics)
    logger.debug("context metrics=%s", metrics)


async def measured(events, target):
    """Scope usage to one iterator step, even when the caller switches tasks."""
    iterator = aiter(events)
    try:
        while True:
            token = _active.set(target)
            try:
                event = await anext(iterator)
            except StopAsyncIteration:
                return
            finally:
                _active.reset(token)
            yield event
    finally:
        close = getattr(iterator, "aclose", None)
        if close:
            await close()


def provider_usage(usage):
    target = _active.get()
    if target is None or usage is None:
        return
    def read(key):
        value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        return value if type(value) is int and value >= 0 else None
    inputs = read("input_tokens")
    if inputs is None:
        inputs = read("prompt_tokens")
    if inputs is not None:
        target["provider_input"] = inputs + (read("cache_read_input_tokens") or 0) + (
            read("cache_creation_input_tokens") or 0)
    outputs = read("output_tokens")
    if outputs is None:
        outputs = read("completion_tokens")
    if outputs is not None:
        target["provider_output"] = outputs
