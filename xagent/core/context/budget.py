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


LAYER_LIMITS = dict(memory_context=2000, relationship_context=1000,
                    working_summary=1500, notebook_context=800, recalled=800)


def bound_layer(name, text):
    """Prefer whole lines, retaining the newest end of a chronological diary."""
    limit = LAYER_LIMITS[name]
    if estimate(text) <= limit:
        return text
    raw = text.encode("utf-8")
    size = limit * 2 - 4
    if name == "memory_context":
        part = raw[-size:].decode("utf-8", "ignore")
        return "…\n" + (part.partition("\n")[2].strip() or part)
    part = raw[:size].decode("utf-8", "ignore")
    complete = part.rpartition("\n")[0].strip()
    return (complete if len(complete) >= len(part) // 2 else part) + "\n…"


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
    """Drop optional matches, then older history, then resident layers as a last resort."""
    bounded = [k for k, v in layers.items() if estimate(v) > LAYER_LIMITS[k]]
    layers = {k: bound_layer(k, v) for k, v in layers.items()}
    history = list(history)
    dropped = []
    while True:
        messages = render(history, **layers)
        cost = estimate(messages)
        if cost <= available:
            return messages, dict(estimated_tokens=cost, available=available, dropped=dropped, bounded=bounded,
                                  layers={k: estimate(v) for k, v in layers.items()})
        # Spend the remaining budget on persistent context before optional matches.
        order = ["recalled", "notebook_context"]
        if len(history) <= 1:
            order.extend(["working_summary", "memory_context", "relationship_context"])
        for name in order:
            if layers.get(name):
                layers[name] = ""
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
