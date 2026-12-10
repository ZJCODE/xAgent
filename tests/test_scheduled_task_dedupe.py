"""Accidental duplicate task creation must not schedule a second delivery."""

import tempfile
import unittest
from pathlib import Path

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

    async def _run_create(self, **overrides):
        kwargs = dict(action="create", task_type="message", content="喝水", title="喝水提醒")
        kwargs.update(overrides)
        with scheduled_delivery_context(self.delivery):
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
