"""Cancellation, batch failure and durable follow-up boundaries."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_agent_inbox as fixtures
from xagent.components.message import MessageStorage
from xagent.core.handlers.model import ChatToolCall
from xagent.core.inbox import AgentInbox, InboxCancelledError, InboxKind
from xagent.core.runtime.task_store import TaskStore
from xagent.core.runtime.tasks import ScheduledDeliveryContext, list_task_records, scheduled_delivery_context
from xagent.core.runtime.turns import TurnStore
from xagent.core.tooling.executor import ToolExecutor
from xagent.integrations.api.chat_service import collect_chat_response
from xagent.tools import scheduler_tool
from xagent.utils.tool_decorator import function_tool


class TurnHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_turns_reject_direct_and_group_steers(self):
        inbox = AgentInbox()
        for kind in (InboxKind.SCHEDULED_TURN, InboxKind.OBSERVATION, InboxKind.USER_TURN):
            for room in (None, "team"):
                scope = dict(channel="api", user_id="alice", room_name=room)
                ticket = inbox.reserve_turn(kind=kind, **scope)
                await inbox.acquire_turn(ticket)
                try:
                    self.assertEqual(inbox.request_steer(ticket.turn_id, "follow", **scope),
                                     kind is InboxKind.USER_TURN)
                    inbox.take_steering()
                finally:
                    inbox.release_turn(ticket)

    async def test_cancel_during_cleanup_releases_unclaimed_lock(self):
        inbox = AgentInbox()
        ticket = inbox.reserve_turn()
        cleaning = asyncio.Event()

        async def watch():
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await asyncio.Event().wait()

        with patch.object(ticket.cancelled, "wait", watch):
            task = asyncio.create_task(inbox.acquire_turn(ticket))
            await asyncio.wait_for(cleaning.wait(), 1)
            self.assertTrue(inbox.busy)
            self.assertIsNone(inbox.current_ticket)
            task.cancel()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertFalse(inbox.busy)
        self.assertEqual(inbox.pending_count, 0)
        await asyncio.wait_for(inbox.acquire_turn(), 1)
        inbox.release_turn()

    async def test_cancel_waiter_does_not_unlock_holder(self):
        inbox = AgentInbox()
        await inbox.acquire_turn()
        holder = inbox.current_ticket
        waiter = inbox.reserve_turn()
        task = asyncio.create_task(inbox.acquire_turn(waiter))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIs(inbox.current_ticket, holder)
        self.assertTrue(inbox.busy)
        inbox.release_turn()
        self.assertFalse(inbox.busy)

    async def test_abort_during_handoff_is_not_lost_and_stale_release_is_ignored(self):
        inbox = AgentInbox()
        ticket = inbox.reserve_turn()
        cleaning, resume = asyncio.Event(), asyncio.Event()

        async def watch():
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await resume.wait()

        with patch.object(ticket.cancelled, "wait", watch):
            task = asyncio.create_task(inbox.acquire_turn(ticket))
            await asyncio.wait_for(cleaning.wait(), 1)
            self.assertTrue(inbox.request_abort(ticket.turn_id))
            resume.set()
            with self.assertRaises(InboxCancelledError):
                await task
        await asyncio.wait_for(inbox.acquire_turn(), 1)
        inbox.release_turn(ticket)
        self.assertTrue(inbox.busy)
        inbox.release_turn()


class BatchLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_failure_stops_queued_work_and_joins_running_tools(self):
        for failure in ("guard", "receipt", "serialization"):
            with self.subTest(failure=failure):
                started, stopped = asyncio.Event(), asyncio.Event()
                seen = []

                async def slow():
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        await asyncio.sleep(0)
                        stopped.set()

                async def bad():
                    return {"invalid": object()}

                async def guard(ctx):
                    seen.append((ctx.name, ctx.user_id))
                    if ctx.name == "bad":
                        await started.wait()
                        if failure == "guard":
                            raise RuntimeError("guard")

                async def receipt(name, safety):
                    if name == "bad" and failure == "receipt":
                        raise RuntimeError("receipt")

                manager = SimpleNamespace(get_tool={"slow": slow, "bad": bad, "late": slow}.get)
                executor = ToolExecutor(manager, None, None, guards=[SimpleNamespace(pre_execute=guard)])
                calls = [ChatToolCall(k, k, "{}") for k in ("slow", "bad", "late")]
                with patch("xagent.core.runtime.task_receipts.record_task_tool", receipt):
                    with self.assertRaises(TypeError if failure == "serialization" else RuntimeError):
                        await asyncio.wait_for(executor.handle_tool_calls(calls, [], 2, user_id="alice"), 1)
                self.assertTrue(stopped.is_set())
                self.assertEqual(seen, [("slow", "alice"), ("bad", "alice")])

    async def test_batch_failure_joins_real_scheduled_write(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tasks"
        store = TaskStore(root)
        schedule = scheduler_tool.create_schedule_task_tool(tasks_dir=str(root))
        started, finished = threading.Event(), threading.Event()
        failed = asyncio.Event()
        enqueue = scheduler_tool.enqueue_scheduled_task

        def observe(**kwargs):
            started.set()
            try:
                return enqueue(**kwargs)
            finally:
                finished.set()

        async def bad():
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            failed.set()
            return {"invalid": object()}

        tools = {"manage_scheduled_tasks": schedule, "bad": bad}
        executor = ToolExecutor(SimpleNamespace(get_tool=tools.get), None, None)
        args = dict(action="create", task_type="message", content="test", delay_seconds=600)
        calls = [ChatToolCall("a", "manage_scheduled_tasks", json.dumps(args)), ChatToolCall("b", "bad", "{}")]
        context = ScheduledDeliveryContext("api", "alice", target={"user_id": "alice"})
        with patch.object(scheduler_tool, "enqueue_scheduled_task", observe), scheduled_delivery_context(context):
            with store.transaction() as db:
                batch = asyncio.create_task(executor.handle_tool_calls(calls, [], 2, user_id="alice"))
                await asyncio.wait_for(failed.wait(), 2)
                done, _ = await asyncio.wait({batch}, timeout=0.05)
                self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
            with self.assertRaises(TypeError):
                await asyncio.wait_for(batch, 3)
            joined = finished.is_set()
            self.assertTrue(await asyncio.to_thread(finished.wait, 2))
        self.assertFalse(done, "batch returned while the write was blocked")
        self.assertTrue(joined)
        self.assertEqual([r.delivery_user_id for r in list_task_records(root)], ["alice"])

    async def test_cancelled_batch_joins_sync_worker_through_repeated_cancellation(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        @function_tool()
        def sync_write():
            started.set()
            if release.wait(3):
                finished.set()

        executor = ToolExecutor(SimpleNamespace(get_tool=lambda _: sync_write), None, None)
        batch = asyncio.create_task(executor.handle_tool_calls([ChatToolCall("1", "sync_write", "{}")], []))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            batch.cancel()
            await asyncio.sleep(0)
            batch.cancel()
            done, _ = await asyncio.wait({batch}, timeout=0.05)
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await batch
        self.assertFalse(done)
        self.assertTrue(finished.is_set())

    async def test_cancelling_queued_sync_tool_never_invokes_it(self):
        loop = asyncio.get_running_loop()
        release = threading.Event()
        called = threading.Event()

        @function_tool()
        def queued():
            called.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            loop.set_default_executor(pool)
            occupying = loop.run_in_executor(None, release.wait, 3)
            task = asyncio.create_task(queued())
            try:
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                self.assertFalse(occupying.done())
            finally:
                release.set()
                await occupying
            await asyncio.to_thread(lambda: None)
        self.assertFalse(called.is_set())

    async def test_tool_timeout_waits_for_worker_and_keeps_timeout_outcome(self):
        started, release, stopped = threading.Event(), threading.Event(), threading.Event()

        @function_tool()
        def slow():
            started.set()
            release.wait(3)
            stopped.set()
            raise OSError("late failure")

        async def limited():
            async with asyncio.timeout(None) as timeout:
                deadline.set_result(timeout)
                await slow()

        deadline = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(limited())
        timer = await deadline
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            timer.reschedule(asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({task}, timeout=0.05)
            self.assertTrue(timer.expired())
        finally:
            release.set()
        with self.assertRaises(TimeoutError):
            await task
        self.assertFalse(done)
        self.assertTrue(stopped.is_set())

    async def test_cancelling_before_children_run_does_not_start_any_tool(self):
        started = []

        async def tool():
            started.append(True)

        executor = ToolExecutor(SimpleNamespace(get_tool=lambda _: tool), None, None)
        batch = asyncio.create_task(executor.handle_tool_calls([ChatToolCall("1", "tool", "{}")], []))
        await asyncio.sleep(0)
        batch.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await batch
        self.assertEqual(started, [])

    async def test_tool_timeout_returns_a_tool_result(self):
        async def slow():
            await asyncio.sleep(0.2)
            return "late"

        executor = ToolExecutor(SimpleNamespace(get_tool=lambda _: slow), None, None)
        messages = []
        with patch("xagent.core.tooling.executor.AgentConfig.TOOL_CALL_TIMEOUT_SECONDS", 0.05):
            result = await asyncio.wait_for(
                executor.handle_tool_calls([ChatToolCall("1", "slow", "{}")], messages),
                1,
            )
        self.assertIsNone(result)
        self.assertIn("timed out", messages[-1]["content"])

    async def test_repeated_cancellation_waits_for_tool_cleanup(self):
        started, closing, release, stopped = (asyncio.Event() for _ in range(4))

        async def slow():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                stopped.set()

        executor = ToolExecutor(SimpleNamespace(get_tool=lambda _: slow), None, None)
        task = asyncio.create_task(executor.handle_tool_calls([ChatToolCall("1", "slow", "{}")], []))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())

    async def test_overlapping_batches_keep_their_own_context(self):
        seen = []
        gates = {user: (asyncio.Event(), asyncio.Event()) for user in ("alice", "bob")}

        async def guard(ctx):
            seen.append((ctx.user_id, ctx.channel, ctx.room_name, ctx.inbox_kind))
            if ctx.name == "pause":
                entered, release = gates[ctx.user_id]
                entered.set()
                await release.wait()

        async def tool():
            return "ok"

        executor = ToolExecutor(SimpleNamespace(get_tool=lambda _: tool), None, None,
                                guards=[SimpleNamespace(pre_execute=guard)])

        def start(user):
            return asyncio.create_task(executor.handle_tool_calls(
                [ChatToolCall(k, k, "{}") for k in ("pause", "second")], [], 1,
                user_id=user, channel=user + "-channel", room_name=user + "-room", inbox_kind=user + "-kind",
            ))

        a = start("alice")
        await asyncio.wait_for(gates["alice"][0].wait(), 1)
        b = start("bob")
        await asyncio.wait_for(gates["bob"][0].wait(), 1)
        gates["alice"][1].set()
        await asyncio.wait_for(a, 1)
        gates["bob"][1].set()
        await asyncio.wait_for(b, 1)
        self.assertEqual(seen, [(u, u + "-channel", u + "-room", u + "-kind")
                                for u in ("alice", "bob", "alice", "bob")])


class FollowupRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model = fixtures._HoldTextModel()

    def agent(self):
        storage = MessageStorage(str(self.root / "messages.db"))
        agent = fixtures.AgentInboxTests()._build_agent(storage, self.model)
        agent.workspace = self.root
        return agent

    async def events(self, agent, text, **kwargs):
        return [e async for e in agent.chat_events(text, user_id="alice", channel="api",
                                                   room_name="lab", event_id=text, **kwargs)]

    async def start(self, agent):
        parent = asyncio.create_task(self.events(agent, "first"))
        self.addAsyncCleanup(self.cancel, parent)
        await asyncio.wait_for(self.model.started.wait(), 2)
        return parent

    async def cancel(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_cancel_after_ack_keeps_history_and_reports_interruption(self):
        agent = self.agent()
        parent = await self.start(agent)
        ack = await self.events(agent, "second", sender_name="Alice")
        self.assertEqual(ack[0]["type"], "steered")
        self.assertEqual((await agent.turn_store.get_status())["pending_steers"], 1)
        await self.cancel(parent)
        self.assertEqual((await agent.turn_store.get_status())["pending_steers"], 0)
        reopened = self.agent()
        await reopened.turn_store.recover()
        retry = await self.events(reopened, "second")
        self.assertEqual(retry[0]["type"], "duplicate")
        self.assertEqual(retry[0]["state"], "interrupted")
        self.assertTrue(retry[0]["needs_review"])
        self.assertEqual(retry[0]["turn_id"], ack[0]["turn_id"])
        response = await collect_chat_response(reopened.chat_events(
            "second", user_id="alice", channel="api", room_name="lab", event_id="second"))
        self.assertTrue(response["needs_review"])
        self.assertEqual(response["state"], "interrupted")
        messages = await reopened.message_storage.get_messages()
        self.assertEqual([m.content for m in messages], ["first", "second"])
        follow = messages[1]
        self.assertEqual((follow.channel, follow.sender_id, follow.room_name), ("api", "alice", "lab"))
        self.assertEqual(follow.metadata["sender_name"], "Alice")
        self.assertTrue(follow.metadata["steer"])
        self.assertEqual(len(self.model.calls), 1)

    async def test_restart_with_pending_keyed_and_direct_steers_without_model_replay(self):
        agent = self.agent()
        await self.start(agent)
        turn = agent.inbox.current_turn_id
        scope = dict(channel="api", user_id="alice", room_name="lab")
        await agent.steer_event(turn, "second", event_id="second", **scope)
        self.assertTrue(await agent.steer(turn, "third", **scope))
        # Reopen committed databases before the old coroutine can run its finally.
        reopened = self.agent()
        await reopened.turn_store.recover()
        await reopened.turn_store.recover()
        messages = await reopened.message_storage.get_messages()
        self.assertEqual([m.content for m in messages], ["first", "second", "third"])
        self.assertTrue(all(m.metadata["turn_id"] == turn for m in messages))
        self.assertEqual(len(self.model.calls), 1)

    async def test_mixed_damaged_and_valid_pending_steers_do_not_block_startup(self):
        agent = self.agent()
        await self.start(agent)
        for text in ("bad-meta", "missing", "bad-ack", "mismatch", "wrong-key", "healthy"):
            self.assertEqual((await self.events(agent, text))[0]["type"], "steered")
        with agent.turn_store._connect() as db:
            keys = {json.loads(raw)["content"]: key for key, raw in db.execute("SELECT * FROM steer_receipts")}
            db.execute("UPDATE pending_steers SET metadata_json='{' WHERE event_key=?", (keys["bad-meta"],))
            db.execute("DELETE FROM steer_receipts WHERE event_key=?", (keys["missing"],))
            db.execute("UPDATE steer_receipts SET ack_json='[' WHERE event_key=?", (keys["bad-ack"],))
            db.execute("UPDATE pending_steers SET turn_id='other' WHERE event_key=?", (keys["mismatch"],))
            db.execute("UPDATE pending_steers SET metadata_json=json_set(metadata_json,'$.event_id','wrong') WHERE event_key=?",
                       (keys["wrong-key"],))
        reopened = self.agent()
        for _ in range(2):
            await reopened.turn_store.recover()
            messages = await reopened.message_storage.get_messages()
            self.assertEqual([m.content for m in messages], ["first", "healthy"])
            status = await reopened.turn_store.get_status()
            self.assertEqual(status["pending_steers"], 5)
            self.assertEqual({row["event_key"] for row in status["steer_issues"]},
                             set(keys.values()) - {keys["healthy"]})
        with reopened.turn_store._connect() as db:
            self.assertEqual(db.execute("SELECT metadata_json FROM pending_steers WHERE event_key=?",
                                        (keys["bad-meta"],)).fetchone()[0], "{")
        for text in keys:
            if text == "healthy":
                continue
            retry = await self.events(reopened, text)
            self.assertEqual(retry[0]["type"], "duplicate")
            self.assertTrue(retry[0]["needs_review"])
        self.model.release.set()
        self.assertEqual((await self.events(reopened, "new chat"))[-1]["type"], "done")
        self.assertEqual(len(self.model.calls), 2)

    async def test_restart_after_history_commit_before_marker_removal_is_idempotent(self):
        agent = self.agent()
        await self.start(agent)
        await self.events(agent, "second")
        store = agent.turn_store
        with store._connect() as db:
            db.execute("""CREATE TRIGGER fail_remove BEFORE DELETE ON pending_steers
                        BEGIN SELECT RAISE(FAIL, 'unavailable'); END""")
        with self.assertLogs("xagent.core.runtime.turns", level="WARNING"):
            await self.agent().turn_store.recover()
        self.assertEqual([m.content for m in await agent.message_storage.get_messages()], ["first", "second"])
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_steers").fetchone()[0], 1)
            db.execute("DROP TRIGGER fail_remove")
        await self.agent().turn_store.recover()
        self.assertEqual([m.content for m in await agent.message_storage.get_messages()], ["first", "second"])
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_steers").fetchone()[0], 0)
        self.assertEqual(len(self.model.calls), 1)

    async def test_failed_admission_rolls_back_without_injecting_and_allows_retry(self):
        agent = self.agent()
        parent = await self.start(agent)
        with agent.turn_store._connect() as db:
            db.execute("""CREATE TRIGGER fail_pending BEFORE INSERT ON pending_steers
                        BEGIN SELECT RAISE(FAIL, 'unavailable'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.events(agent, "second")
        self.assertFalse(agent.inbox.has_pending_steer())
        with agent.turn_store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM steer_receipts").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_pending")
        ack = await self.events(agent, "second")
        self.model.release.set()
        await asyncio.wait_for(parent, 2)
        self.assertEqual(ack[0]["type"], "steered")
        self.assertEqual(await self.events(self.agent(), "second"), ack)
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(sum(m.content == "second" for m in await agent.message_storage.get_messages()), 1)

    async def test_timeout_preserves_followup_with_original_terminal_state(self):
        agent = self.agent()

        async def timeout(**kwargs):
            self.model.started.set()
            await self.model.release.wait()
            yield {"type": "message_start"}
            raise TimeoutError("operation timeout")

        agent._drive_claimed_turn = timeout
        parent = await self.start(agent)
        await self.events(agent, "second")
        self.model.release.set()
        reply = await asyncio.wait_for(parent, 2)
        self.assertEqual(reply[-2]["error_code"], "timeout")
        self.assertTrue(reply[-2]["needs_review"])
        retry = await self.events(agent, "second")
        self.assertEqual(retry[0]["state"], "timeout")
        self.assertEqual([m.content for m in await agent.message_storage.get_messages()], ["first", "second"])
        self.assertFalse(agent.inbox.busy)

    async def test_old_receipts_remain_readable_without_replaying_old_inputs(self):
        path = self.root / "legacy.sqlite3"
        ack = dict(type="steered", turn_id="parent", event_id="follow", request_id="request", content="old")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE steer_receipts(event_key TEXT PRIMARY KEY, ack_json TEXT NOT NULL)")
            db.execute("INSERT INTO steer_receipts VALUES(?,?)", ("key", json.dumps(ack)))
        store = TurnStore(path)
        self.assertEqual(await store.recover(), 0)
        receipt, fresh = await store.begin(event_key="key")
        self.assertFalse(fresh)
        self.assertEqual(receipt["events"][0], ack)
        self.assertEqual(await store.list_records(), [])

    async def test_failed_followup_commit_during_final_reply_cannot_restart_model(self):
        agent = self.agent()
        parent = await self.start(agent)
        saving, resume = asyncio.Event(), asyncio.Event()
        finish = agent.turn_store.finish_admission

        async def fail(record, **options):
            if options.get("steer"):
                saving.set()
                await resume.wait()
                raise OSError("write failed")
            return await finish(record, **options)

        with patch.object(agent.turn_store, "finish_admission", fail):
            follow = asyncio.create_task(self.events(agent, "second"))
            await asyncio.wait_for(saving.wait(), 1)
            self.model.release.set()
            try:
                async with asyncio.timeout(1):
                    while agent.inbox.can_steer(agent.inbox.current_turn_id, channel="api",
                                                user_id="alice", room_name="lab"):
                        await asyncio.sleep(0)
            finally:
                resume.set()
            with self.assertRaises(OSError):
                await follow
        events = await asyncio.wait_for(parent, 2)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual([e["phase"] for e in events if e["type"] == "message_done"], ["final"])

    async def test_cancel_after_injection_does_not_reinsert_or_reexecute(self):
        agent = self.agent()
        received = asyncio.Event()
        generate = self.model.model_turn_events

        async def hold_second(**kwargs):
            if self.model.calls:
                received.set()
                await asyncio.Event().wait()
            async for event in generate(**kwargs):
                yield event

        self.model.model_turn_events = hold_second
        parent = await self.start(agent)
        await self.events(agent, "second")
        self.model.release.set()
        await asyncio.wait_for(received.wait(), 2)
        await self.cancel(parent)
        reopened = self.agent()
        await reopened.turn_store.recover()
        retry = await asyncio.wait_for(self.events(reopened, "second"), 1)
        self.assertEqual(retry[0]["state"], "interrupted")
        self.assertEqual(sum(m.content == "second" for m in await reopened.message_storage.get_messages()), 1)


class TurnStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_crash_before_weixin_execution_can_be_claimed_by_only_one_consumer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "turns.db"
            options = dict(event_key="account-scoped", event_id="one", channel="weixin", execution_started=False)
            original, _ = await TurnStore(path).begin(**options)
            # Simulate process death with the claim still in accepting state.
            store = TurnStore(path)
            self.assertEqual(await store.recover(), 1)
            claims = await asyncio.gather(store.begin(**options), TurnStore(path).begin(**options))
            self.assertEqual(sum(fresh for _, fresh in claims), 1)
            winner = next(record for record, fresh in claims if fresh)
            self.assertEqual(winner["turn_id"], original["turn_id"])
            await store.finish_admission(winner)  # Queue rejected the restored input.
            retry, fresh = await store.begin(**options)
            self.assertTrue(fresh)
            self.assertEqual(retry["turn_id"], original["turn_id"])
            await store.update(retry["turn_id"], state="running", execution_started=True)
            await store.recover()
            self.assertFalse((await store.begin(**options))[1])

    async def test_uncertain_weixin_claims_are_not_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TurnStore(Path(tmp) / "turns.db")
            for key, flags in (("old", {}), ("tool", {"execution_started": False, "side_effect_started": True})):
                await store.begin(event_key=key, channel="weixin", **flags)
                await store.recover()
                record, fresh = await store.begin(event_key=key, channel="weixin", execution_started=False)
                self.assertFalse(fresh)
                self.assertTrue(record["needs_review"])

    async def test_legacy_store_status_and_recovery_skip_terminal_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE turns(turn_id TEXT PRIMARY KEY, event_key TEXT UNIQUE, record_json TEXT)")
                db.executemany("INSERT INTO turns VALUES(?,?,?)", [
                    (key, key, json.dumps({"state": state, "turn_id": key, "events": ["preserved"]}))
                    for key, state in enumerate(("completed", "accepting", "accepted", "running"))
                ])
                db.execute("INSERT INTO turns VALUES('bad','bad','{')")
            db.close()
            store = TurnStore(path)
            with patch.object(store, "_list_records", side_effect=AssertionError("full scan")):
                self.assertEqual(await store.recover(), 3)
                self.assertEqual(await store.recover(), 0)
                self.assertEqual(await store.get_status(), {
                    "states": {"completed": 1, "interrupted": 3, "invalid": 1},
                    "needs_review": 4, "pending_steers": 0,
                })
            with store._connect() as db:
                rows = db.execute("SELECT record_json FROM turns WHERE turn_id != 'bad'").fetchall()
            self.assertTrue(all(json.loads(row[0])["events"] == ["preserved"] for row in rows))
