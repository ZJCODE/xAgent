"""Estimated initial turn budget. Tool iterations retain their existing lifecycle."""
import json
import os
from dataclasses import dataclass


def _text_units(text):
    """Quarter tokens. Approximate four ASCII characters or one Han character per token."""
    size = len(text.encode("utf-8"))
    return size + (size - len(text)) // 2


def estimate(value):
    if isinstance(value, (list, tuple)):
        return sum(estimate(item) + 4 for item in value)
    if isinstance(value, dict):
        if value.get("type") == "image_url":
            return 1536
        return sum(estimate(k) + estimate(v) + 2 for k, v in value.items())
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return (_text_units(text) + 3) // 4


SOFT_TARGETS = dict(memory_context=2000, relationship_context=1000,
                    working_summary=1500, notebook_context=800, recalled=800)


class Entries(str):
    """Rendered text with trusted boundaries supplied by the producer, never inferred from user text."""

    def __new__(cls, parts, separator="\n", *, newest_last=False):
        parts = tuple(parts)
        value = super().__new__(cls, separator.join(parts))
        value.parts = parts
        value.separator = separator
        value.newest_last = newest_last
        return value

    def shrink(self, target, minimum):
        # One pass over entries, even for very long diaries.
        size = _text_units(self)
        separator = _text_units(self.separator)
        count = len(self.parts)
        while count > minimum and size > target * 4:
            part = self.parts[-count if self.newest_last else count - 1]
            size -= _text_units(part) + separator
            count -= 1
        if not count:
            return ""
        parts = self.parts[-count:] if self.newest_last else self.parts[:count]
        return Entries(parts, self.separator, newest_last=self.newest_last)


def setting(key, default):
    try:
        return max(0, int(os.getenv("XAGENT_CONTEXT_" + key, default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Budget:
    limit: int = 16000
    window: int = 0
    margin: int = 1500

    @classmethod
    def configured(cls):
        return cls(setting("LIMIT", 16000), setting("WINDOW", 0), setting("MARGIN", 1500))

    def available(self, fixed, output):
        if not self.window:
            return self.limit
        return max(0, min(self.limit, self.window - estimate(fixed) - output - self.margin))


class ContextOverflow(ValueError):
    pass


def fit(render, history, layers, current, available):
    """Render first. Only reclaim space if the combined prompt is too large."""
    layers = dict(layers)
    history = list(history)
    dropped = []
    bounded = set()
    priority = ("recalled", "notebook_context", "working_summary", "memory_context", "relationship_context")
    while True:
        messages = render(history, **layers)
        cost = estimate(messages)
        if cost <= available:
            return messages, dict(estimated_tokens=cost, available=available, dropped=dropped,
                                  bounded=sorted(bounded), layers={k: estimate(v) for k, v in layers.items()})

        # A single impossible entry must not evict all other context.
        impossible = next((key for key in priority
                           if (value := layers.get(key)) and estimate(value) > available
                           and (not isinstance(value, Entries) or len(value.parts) == 1)), None)
        if impossible:
            layers[impossible] = ""
            bounded.discard(impossible)
            dropped.append(impossible)
            continue

        # Reclaim borrowed space before sacrificing layers within their targets.
        order = ("recalled", "notebook_context", "memory_context", "relationship_context")
        excess = cost - available
        for name in order:
            text = layers.get(name)
            if not isinstance(text, Entries) or estimate(text) <= SOFT_TARGETS[name]:
                continue
            target = max(SOFT_TARGETS[name], estimate(text) - excess)
            if len(text.parts) < 2:
                continue
            smaller = text.shrink(target, minimum=1)
            if smaller != text:
                layers[name] = smaller
                bounded.add(name)
                break
        else:
            # Discard lower-ranked matches, then older turns. Keep the summary atomic.
            choices = priority if len(history) <= 1 else priority[:2]
            for name in choices:
                text = layers.get(name)
                if not text:
                    continue
                smaller = text.shrink(estimate(text) - excess, 0) if isinstance(text, Entries) else ""
                layers[name] = smaller
                if smaller:
                    bounded.add(name)
                else:
                    bounded.discard(name)
                    dropped.append(name)
                break
            else:
                if history == [current]:
                    raise ContextOverflow("Current turn exceeds estimated context budget")
                history = history[max(1, len(history) // 4):]
                if current not in history:
                    history.append(current)
                if "history" not in dropped:
                    dropped.append("history")
