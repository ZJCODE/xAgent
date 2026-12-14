"""Per-Agent, bounded and content-free turn diagnostics."""
import hashlib
import json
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


async def measured(events, target, timing=None):
    """Scope usage to one iterator step, even when the caller switches tasks."""
    iterator = aiter(events)
    try:
        while True:
            token = _active.set(target)
            start = perf_counter()
            try:
                event = await anext(iterator)
            except StopAsyncIteration:
                return
            finally:
                _active.reset(token)
                if timing is not None:
                    timing.model_seconds += perf_counter() - start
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


class TurnTiming:
    """Only counters leave the turn. A repeated request can be intentional."""

    def __init__(self, report):
        self.start = perf_counter()
        self.report = report
        self.seen = set()
        self.model_seconds = 0
        report.update(model_ms=[], tool_calls=0, repeat_calls=0, tool_chars=0,
                      tokens_in=0, tokens_out=0)

    def first_text(self):
        self.report.setdefault("first_text_ms", round((perf_counter() - self.start) * 1000))

    def finish_model(self):
        self.report["model_ms"] = [*self.report["model_ms"], round(self.model_seconds * 1000, 2)]
        self.model_seconds = 0

    def add_usage(self, usage):
        """Accumulate one model iteration's provider token counts."""
        if not usage:
            return
        self.report["tokens_in"] += usage.get("provider_input", 0)
        self.report["tokens_out"] += usage.get("provider_output", 0)

    def tools(self, calls, messages):
        for call in calls:
            args = call.arguments
            try:
                args = json.dumps(json.loads(args), sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError, RecursionError):
                pass
            key = (call.name, hashlib.sha256(str(args).encode(errors="replace")).digest())
            self.report["repeat_calls"] += int(key in self.seen)
            self.seen.add(key)
        self.report["tool_calls"] += len(calls)
        for message in messages:
            if message.get("role") == "tool":
                value = message.get("content")
            elif message.get("type") == "function_call_output":
                value = message.get("output")
            else:
                continue
            if isinstance(value, str):
                self.report["tool_chars"] += len(value)

    def log(self, turn_id):
        r = self.report
        logger.info("Turn timing turn_id=%s first_text_ms=%s rounds=%s model_ms=%s "
                    "tokens_in=%s tokens_out=%s tool_calls=%s repeat_calls=%s tool_chars=%s",
                    turn_id, r.get("first_text_ms"), len(r["model_ms"]), r["model_ms"],
                    r["tokens_in"], r["tokens_out"],
                    r["tool_calls"], r["repeat_calls"], r["tool_chars"])
