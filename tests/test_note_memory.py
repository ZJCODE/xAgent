"""Tests for the single-file notebook format."""
import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from xagent.components.memory import Note, NoteStore


class NoteStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = NoteStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    async def test_new_note_is_one_self_contained_markdown_file(self):
        note = await self.store.create(Note(id="", title="交付先报结果", body="先报告结果，再说明细节。", keys=("交付", "结果")))
        path = self.store.path_for(note.id)
        self.assertEqual(path.name, "交付先报结果.md")
        text = path.read_text()
        self.assertIn(f"id: '{note.id}'", text)
        self.assertIn("title: 交付先报结果", text)
        self.assertIn("keys: [交付, 结果]", text)
        self.assertNotIn("source:", text)
        self.assertNotIn("messages:", text)
        self.assertNotIn("links:", text)
        self.assertFalse((self.store.root / ".metadata").exists())
        self.assertEqual(await self.store.read(note.id), replace(note, links=(), source={}))

    async def test_title_rename_keeps_id_and_only_changes_one_file(self):
        note = await self.store.create(Note(id="", title="旧标题", body="结论。"))
        renamed = replace(note, title="新标题")
        await self.store.write(renamed)
        self.assertFalse((self.store.root / "旧标题.md").exists())
        self.assertTrue((self.store.root / "新标题.md").exists())
        self.assertEqual((await self.store.read(note.id)).title, "新标题")

    async def test_existing_id_in_frontmatter_is_enough_to_reopen(self):
        path = self.store.root / "手工笔记.md"
        path.write_text("---\nid: '202612190001'\ntitle: 手工笔记\nkeys: [手工]\nupdated: 2026-12-19\n---\n\n可读结论。\n")
        note = await self.store.read("202612190001")
        self.assertEqual(note.title, "手工笔记")
        self.assertEqual(note.body, "可读结论。")

    async def test_search_and_recall_use_only_title_keys_and_body(self):
        await self.store.create(Note(id="", title="SQLite 离线存储", body="离线部署使用 SQLite。", keys=("SQLite", "离线")))
        self.assertEqual(len(await self.store.search(("SQLite",))), 1)
        self.assertEqual(len(await self.store.recall("请检查离线存储", limit=4)), 1)

    async def test_notes_have_no_link_graph(self):
        one = await self.store.create(Note(id="", title="一个结论", body="内容。"))
        two = await self.store.create(Note(id="", title="另一个结论", body="内容。", links=(one.id,)))
        self.assertEqual(await self.store.backlinks(one.id), [])
        self.assertEqual(await self.store.neighbours(one), [])
        self.assertEqual((await self.store.read(two.id)).links, ())

    async def test_retirement_removes_active_file_and_keeps_recovery_copy(self):
        note = await self.store.create(Note(id="", title="已结束规则", body="旧结论。"))
        await self.store.retire(note, [])
        self.assertIsNone(await self.store.read(note.id))
        self.assertTrue((self.store.root / ".archive" / f"{note.id}.json").exists())

    async def test_concurrent_create_ids_are_distinct(self):
        notes = await asyncio.gather(*(self.store.create(Note(id="", title=f"结论{i}", body="内容。")) for i in range(4)))
        self.assertEqual(len({n.id for n in notes}), 4)
        self.assertEqual(await self.store.count(), 4)


if __name__ == "__main__":
    unittest.main()
