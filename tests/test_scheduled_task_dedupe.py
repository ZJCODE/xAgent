"""Accidental duplicate task creation must not schedule a second delivery."""

import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

from xagent.core.runtime import (
    ScheduledDeliveryContext,
    find_duplicate_scheduled_task,
    list_task_records,
    scheduled_delivery_context,
)
from xagent.tools.scheduler_tool import create_schedule_task_tool


class ScheduledTaskDedupeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tasks"
        self.tool = create_schedule_task_tool(tasks_dir=str(self.root))
        self.delivery = ScheduledDeliveryContext(channel="weixin", user_id="jun", target={"user_id": "jun"})

    def tearDown(self):
        self._tmp.cleanup()

    async def _run_create(self, *, delivery=None, **overrides):
        kwargs = dict(action="create", task_type="message", content="喝水", title="喝水提醒")
        kwargs.update(overrides)
        with scheduled_delivery_context(delivery or self.delivery):
            return await self.tool(**kwargs)

    async def test_identical_create_returns_existing_task_instead_of_a_second_one(self):
        first = await self._run_create(run_at="2099-01-01 15:00:00")
        second = await self._run_create(run_at="2099-01-01 15:00:00")

        self.assertTrue(first["ok"])
        self.assertFalse(first.get("deduplicated"))
        self.assertTrue(second["ok"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["task"]["task_id"], first["task"]["task_id"])
        self.assertIn("already scheduled", second["note"])
        self.assertEqual(len(list_task_records(self.root)), 1)

    async def test_different_time_or_content_still_creates_a_new_task(self):
        await self._run_create(run_at="2099-01-01 15:00:00")
        other_time = await self._run_create(run_at="2099-01-01 16:00:00")
        other_text = await self._run_create(run_at="2099-01-01 15:00:00", content="喝水 500ml")

        self.assertFalse(other_time.get("deduplicated"))
        self.assertFalse(other_text.get("deduplicated"))
        self.assertEqual(len(list_task_records(self.root)), 3)

    async def test_identical_recurring_task_is_not_scheduled_twice(self):
        recurrence = [{"kind": "daily", "time": "22:00:00"}]
        first = await self._run_create(task_type="agent", recurrence=recurrence)
        second = await self._run_create(task_type="agent", recurrence=recurrence)

        self.assertFalse(first.get("deduplicated"))
        self.assertTrue(second["deduplicated"])
        self.assertEqual(len(list_task_records(self.root)), 1)

    async def test_concurrent_creates_share_one_task(self):
        workers = 8
        start = Barrier(workers)

        def create():
            start.wait(timeout=10)
            return asyncio.run(self._run_create(run_at="2099-01-01 15:00:00"))

        with ThreadPoolExecutor(workers) as pool:
            requests = [pool.submit(create) for _ in range(workers)]
            results = [await asyncio.wrap_future(request) for request in requests]

        self.assertTrue(all(result["ok"] for result in results), results)
        self.assertEqual(sum(bool(r.get("deduplicated")) for r in results), workers - 1)
        self.assertEqual(len({r["task"]["task_id"] for r in results}), 1)
        self.assertEqual(len(list_task_records(self.root)), 1)

    async def test_daily_schedule_uses_its_local_timezone(self):
        rules = [{"kind": "daily", "time": "09:00"}]
        shanghai = await self._run_create(recurrence=rules, timezone="Asia/Shanghai")
        new_york = await self._run_create(recurrence=rules, timezone="America/New_York")
        retry = await self._run_create(recurrence=rules, timezone="America/New_York")

        self.assertNotEqual(shanghai["task"]["task_id"], new_york["task"]["task_id"])
        self.assertEqual(retry["task"]["task_id"], new_york["task"]["task_id"])

    async def test_interval_schedule_distinguishes_first_tick(self):
        end = datetime.now(timezone.utc) + timedelta(hours=2)
        window = dict(interval_seconds=600, end_at=end.isoformat(), timezone="UTC")
        early = await self._run_create(**window, delay_seconds=60)
        later = await self._run_create(**window, delay_seconds=300)

        self.assertNotEqual(early["task"]["task_id"], later["task"]["task_id"])
        self.assertNotEqual(early["task"]["next_run_at"], later["task"]["next_run_at"])
        retry = await self._run_create(**window, start_at=early["task"]["next_run_at"])
        self.assertEqual(retry["task"]["task_id"], early["task"]["task_id"])

    async def test_only_the_same_delivery_target_is_reused(self):
        async def create(device, source):
            delivery = ScheduledDeliveryContext(
                channel="voice", user_id="jun", target={"user_id": "jun", "device_id": device},
                metadata={"request_id": source},
            )
            return await self._run_create(delivery=delivery, run_at="2099-01-01 15:00:00")

        first = await create("A", "request-1")
        second = await create("B", "request-2")
        retry = await create("B", "request-3")
        self.assertNotEqual(first["task"]["task_id"], second["task"]["task_id"])
        self.assertEqual(second["task"]["target"]["device_id"], "B")
        self.assertEqual(retry["task"]["task_id"], second["task"]["task_id"])

    async def test_compares_effective_execution_settings_after_validation(self):
        when = dict(run_at="2099-01-01 15:00:00")
        first = await self._run_create(**when)
        defaults = await self._run_create(**when, execution={"max_lateness_seconds": 86400, "block_on_uncertain": False})
        self.assertEqual(first["task"]["task_id"], defaults["task"]["task_id"])
        for settings in ({"max_lateness_seconds": -1}, {"block_on_uncertain": 1}, {"unknown": True}):
            with self.subTest(settings=settings):
                invalid = await self._run_create(**when, execution=settings)
                self.assertFalse(invalid["ok"])
        for settings in ({"max_lateness_seconds": 60}, {"block_on_uncertain": True}):
            with self.subTest(settings=settings):
                changed = await self._run_create(**when, execution=settings)
                self.assertNotEqual(first["task"]["task_id"], changed["task"]["task_id"])
                self.assertEqual(changed["task"]["execution"], settings)
        self.assertEqual(len(list_task_records(self.root)), 3)

    async def test_content_preserves_internal_whitespace(self):
        when = dict(run_at="2099-01-01 15:00:00")
        ids = set()
        for content in ("first second", "first\nsecond", "first  second"):
            task = (await self._run_create(**when, content=content))["task"]
            retry = await self._run_create(**when, content=f"  {content}\n")
            self.assertEqual(task["content"], content)
            self.assertEqual(task["task_id"], retry["task"]["task_id"])
            ids.add(task["task_id"])
        self.assertEqual(len(ids), 3)

    async def test_paused_task_still_counts_as_scheduled_and_findable(self):
        first = await self._run_create(run_at="2099-01-01 15:00:00")
        task_id = first["task"]["task_id"]
        await self.tool(action="pause", task_id=task_id)
        again = await self._run_create(run_at="2099-01-01 15:00:00")

        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["task"]["status"], "paused")
        self.assertEqual(len(list_task_records(self.root)), 1)

    async def test_helper_ignores_other_channels_and_completed_tasks(self):
        first = await self._run_create(run_at="2099-01-01 15:00:00")
        match = find_duplicate_scheduled_task(
            self.root, task_type="message", content="喝水",
            run_at="2099-01-01 15:00:00", channel="weixin", user_id="jun",
        )
        elsewhere = find_duplicate_scheduled_task(
            self.root, task_type="message", content="喝水",
            run_at="2099-01-01 15:00:00", channel="local", user_id="jun",
        )
        self.assertIsNotNone(match)
        self.assertIsNone(elsewhere)

        await self.tool(action="delete", task_id=first["task"]["task_id"])
        after_delete = find_duplicate_scheduled_task(
            self.root, task_type="message", content="喝水",
            run_at="2099-01-01 15:00:00", channel="weixin", user_id="jun",
        )
        self.assertIsNone(after_delete)


if __name__ == "__main__":
    unittest.main()
