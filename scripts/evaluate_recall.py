"""Offline retrieval regression set. No production history or model calls."""
import asyncio
from datetime import datetime
from pathlib import Path
import re
import tempfile

from xagent.components.message.recall_index import rebuild
from xagent.components.message.sqlite_messages import MessageStorage
from xagent.core.context.audience import memory_scope
from xagent.tools.memory_tool import create_search_memory_tool
from xagent.core.context.models import ContextRequest
from xagent.core.context.retrieval import recall
from xagent.core.handlers.message import MessageHandler
from xagent.schemas import Message, RoleType


# Year, speaker, statement. Tuple position + 1 is the stable source ID.
RECORDS = [
    (2022, "alice", "我住在深圳"),
    (2023, "alice", "我和合伙人开始创业"),
    (2024, "alice", "我已经搬到杭州了"),
    (2025, "alice", "The robotics prototype uses a quartz clock"),
    (2025, "alice", "Call me Alex"),
    (2025, "alice", "SQLite 中的日记索引已经完成"),
    (2025, "alice", "Please call me Sam"),
    (2025, "bob", "我住在北京"),
    (2025, "bob", "The robotics prototype uses a private key"),
    (2025, "bob", "Please call me Blake"),
    (2025, "alice", "明天带小猫去医院体检"),
    (2025, "alice", "周末去西湖散步"),
    (2025, "alice", "新版 API 的名字是 Snowdrop"),
]
# Speaker, question, required IDs, forbidden same-speaker IDs.
CASES = [
    ("alice", "我现在住在哪里？", {3}, {1}),
    ("alice", "2022年我住在哪里？", {1}, {3}),
    ("alice", "终于拿到投资了", {2}, set()),
    ("alice", "What clock did the prototype use?", {4}, set()),
    ("alice", "What should you call me?", {7}, {5}),
    ("alice", "SQLite 索引进展如何？", {6}, set()),
    ("bob", "我住在哪里", {8}, set()),
    ("bob", "robotics prototype", {9}, set()),
    ("bob", "my name", {10}, set()),
    ("alice", "小猫体检", {11}, set()),
    ("alice", "西湖散步", {12}, set()),
    ("alice", "snowdrop", {13}, set()),
    ("alice", "unrelated zeppelin", set(), set(range(1, 14))),
]


async def evaluate():
    with tempfile.TemporaryDirectory() as tmp:
        storage = MessageStorage(str(Path(tmp) / "timeline.db"))
        handler = MessageHandler(storage)
        history = [Message(role=RoleType.USER, sender_id=user, channel="web", content=text,
                           timestamp=datetime(year, 1, 1).timestamp()) for year, user, text in RECORDS]
        history.extend(Message(role=RoleType.USER, sender_id=user, channel="web",
                               content=f"weather bulletin {i}", timestamp=datetime(2025, 10, 1).timestamp())
                       for i in range(150) for user in ("alice", "bob"))
        await storage.add_messages(history)
        rebuild(storage.path)
        # Explicit tool inputs, not model-generated. Keep original automatic scores visible.
        probes = {1: ("搬到", "moved"), 3: ("创业", "startup"), 5: ("call",), 9: ("call",)}
        misses = leaks = hits = targets = recovered = 0
        for i, (user, text, expected, forbidden) in enumerate(CASES, 1):
            current = Message(role=RoleType.USER, sender_id=user, channel="web", content=text,
                              timestamp=datetime(2026, 1, 1).timestamp())
            result, _ = await recall(ContextRequest(handler, current, user), [current])
            ids = set(map(int, re.findall(r"messages:(\d+)", result)))
            foreign = {j for j, (_, speaker, _) in enumerate(RECORDS, 1) if user != speaker}
            bad = ids & (forbidden | foreign)
            hits += len(expected & ids)
            targets += len(expected)
            leaks += len(bad)
            if expected - ids or bad:
                misses += 1
                if i in probes:
                    with memory_scope(current, storage, None):
                        active = (await create_search_memory_tool(None)(
                            query=list(probes[i]), source="messages"))["results"]
                    active_ids = {int(hit["ref"].split(":")[1]) for hit in active}
                    if expected <= active_ids and not foreign & active_ids:
                        recovered += 1
                print(f"case={i} missing={sorted(expected - ids)} forbidden={sorted(bad)}")
        print(f"cases={len(CASES)} failed={misses} recall@3={hits}/{targets} forbidden={leaks}")
        print(f"explicit tool probes found target in {recovered}/{misses} failed cases; "
              "dated alternatives may coexist, answer accuracy untested")
        return misses


if __name__ == "__main__":
    raise SystemExit(bool(asyncio.run(evaluate())))
