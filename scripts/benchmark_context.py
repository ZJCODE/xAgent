"""Run with python -m scripts.benchmark_context. Synthetic data, no provider."""
import argparse
import asyncio
import statistics
from itertools import repeat
import tempfile
import time
from pathlib import Path

from xagent.components.message.recall_index import rebuild
from xagent.components.message.sqlite_messages import MessageStorage
from xagent.core.context.models import ContextRequest
from xagent.core.context.retrieval import recall
from xagent.core.handlers.message import MessageHandler


async def benchmark(size):
    with tempfile.TemporaryDirectory() as tmp:
        storage = MessageStorage(str(Path(tmp) / "messages.db"))
        handler = MessageHandler(storage)
        historical = await handler.store_user_message("robotics seed funding", "a", channel="web")
        template = historical.model_copy(update={"content": "unrelated weather report", "metadata": {}})
        with storage._connect() as db:
            db.executemany("INSERT INTO messages(timestamp,message_json) VALUES(?,?)",
                           repeat((template.timestamp, template.model_dump_json()), size))
        current = await handler.store_user_message("robotics", "a", channel="web")
        request = ContextRequest(handler, current, "a")
        then = time.perf_counter()
        rebuild(storage.path)
        print(f"offline rebuild={time.perf_counter()-then:.2f}s")
        timings = []
        for _ in range(30):
            start = time.perf_counter()
            result, stats = await recall(request, [current])
            timings.append((time.perf_counter() - start) * 1000)
            if "seed funding" not in result:
                raise RuntimeError(f"Expected evidence missing: {stats}")
        p95 = statistics.quantiles(timings, n=20, method="inclusive")[18]
        print(f"rows={size} first={timings[0]:.2f}ms median={statistics.median(timings):.2f}ms "
              f"p95={p95:.2f}ms hits=30/30 (fully indexed)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100000)
    asyncio.run(benchmark(parser.parse_args().rows))
