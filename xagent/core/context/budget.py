"""Estimated initial turn budget. Tool iterations retain their existing lifecycle."""
import json
import os
from dataclasses import dataclass


def estimate(value):
    if isinstance(value, (list, tuple)):
        return sum(estimate(item) + 4 for item in value)
    if isinstance(value, dict):
        if value.get("type") == "image_url":
            return 1536
        return sum(estimate(k) + estimate(v) + 2 for k, v in value.items())
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return (len(text.encode("utf-8")) + 1) // 2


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
        return min(self.limit, self.window - estimate(fixed) - output - self.margin)


class ContextOverflow(ValueError):
    pass


def fit(render, history, layers, current, available):
    """Drop whole optional blocks, then oldest history. Keep the current record."""
    layers = dict(layers)
    history = list(history)
    dropped = []
    while True:
        messages = render(history, **layers)
        cost = estimate(messages)
        if cost <= available:
            return messages, dict(estimated_tokens=cost, available=available, dropped=dropped,
                                  layers={k: estimate(v) for k, v in layers.items()})
        for name in ("memory_context", "notebook_context", "relationship_context",
                     "recalled", "working_summary"):
            if layers.get(name):
                layers[name] = ""
                dropped.append(name)
                break
        else:
            if len(history) <= 1:
                if history == [current]:
                    raise ContextOverflow("Current turn exceeds estimated context budget")
                history = [current]
            else:
                history = history[max(1, len(history) // 4):]
                if current not in history:
                    history.append(current)
            dropped.append("history")
