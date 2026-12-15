"""Per-Agent, bounded and content-free turn diagnostics."""
import hashlib
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter, time

logger = logging.getLogger(__name__)
_active = ContextVar("xagent_usage", default=None)


def record(start, target=None, **counts):
    metrics = dict(counts, at=int(time() * 1000), build_ms=round((perf_counter() - start) * 1000, 2))
    if target is not None:
        target.update(metrics)
    logger.debug("context metrics=%s", metrics)


_TOTALS = {"provider_input": "tokens_in", "provider_output": "tokens_out",
           "provider_cached": "tokens_cached"}


@dataclass
class _Usage:
    target: dict
    timing: "TurnTiming | None"
    started: bool = False
    counts: dict = field(default_factory=dict)


def provider_request():
    """Commit the previous attempt on retry. The Agent commits the final attempt."""
    state = _active.get()
    if state is None:
        return
    if state.started:
        if state.timing is not None:
            state.timing.add_usage(state.target)
        for key in _TOTALS:
            state.target.pop(key, None)
        state.counts.clear()
    state.started = True


async def measured(events, target, timing=None):
    """Scope usage to one iterator step, even when the caller switches tasks."""
    iterator = aiter(events)
    state = _Usage(target, timing)
    try:
        while True:
            token = _active.set(state)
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


def _count(obj, name):
    value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
    return value if type(value) is int and value >= 0 else None


def provider_usage(usage):
    """Merge cumulative snapshots, retaining fields omitted by later stream events."""
    state = _active.get()
    if state is None or usage is None:
        return
    counts, target = state.counts, state.target
    for key in ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens", "prompt_cache_hit_tokens"):
        if (value := _count(usage, key)) is not None:
            counts[key] = value
    for key in ("input_tokens_details", "prompt_tokens_details"):
        details = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        if (value := _count(details, "cached_tokens")) is not None:
            counts["cached_tokens"] = value

    # Anthropic reports cache reads and writes separately from regular input.
    if "input_tokens" in counts:
        target["provider_input"] = (counts["input_tokens"] + counts.get("cache_read_input_tokens", 0)
                                    + counts.get("cache_creation_input_tokens", 0))
    elif "prompt_tokens" in counts:
        target["provider_input"] = counts["prompt_tokens"]
    for key in ("cache_read_input_tokens", "cached_tokens", "prompt_cache_hit_tokens"):
        if key in counts:
            target["provider_cached"] = counts[key]
            break
    outputs = counts.get("output_tokens", counts.get("completion_tokens"))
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
                      tokens_in=None, tokens_out=None, tokens_cached=None, tokens_partial=[])
        self.missing = set()

    def first_text(self):
        self.report.setdefault("first_text_ms", round((perf_counter() - self.start) * 1000))

    def finish_model(self):
        self.report["model_ms"] = [*self.report["model_ms"], round(self.model_seconds * 1000, 2)]
        self.model_seconds = 0

    def add_usage(self, usage):
        """Sum reported counts and flag totals with gaps across attempts."""
        for key, total in _TOTALS.items():
            value = usage.get(key) if usage else None
            if value is None:
                self.missing.add(total)
            else:
                self.report[total] = (self.report[total] or 0) + value
        self.report["tokens_partial"] = [k for k in _TOTALS.values()
                                         if k in self.missing and self.report[k] is not None]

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
                    "tokens_in=%s tokens_out=%s tokens_cached=%s tokens_partial=%s "
                    "tool_calls=%s repeat_calls=%s tool_chars=%s",
                    turn_id, r.get("first_text_ms"), len(r["model_ms"]), r["model_ms"],
                    r["tokens_in"], r["tokens_out"], r["tokens_cached"], ",".join(r["tokens_partial"]) or "-",
                    r["tool_calls"], r["repeat_calls"], r["tool_chars"])
