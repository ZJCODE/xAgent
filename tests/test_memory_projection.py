"""Tests for atomic, whole-note projection updates."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from xagent.components.memory import Note, NoteStore
from xagent.core.journal import JournalLLMService
from xagent.core.memory_projection import _note_for_prompt


class SimpleProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = NoteStore(self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_prompt_exposes_one_complete_note(self):
        note = await self.store.create(Note(id="", title="安装包名", body="官方包名是 myxagent。", keys=("包名",)))
        self.assertEqual(_note_for_prompt(note), {
            "id": note.id, "title": "安装包名", "keys": ["包名"],
            "body": "官方包名是 myxagent。",
        })

    async def test_projection_schema_uses_body_without_claims_links_or_messages(self):
        schema = JournalLLMService._build_projection_response_format()["json_schema"]["schema"]
        note_schema = schema["properties"]["notes"]["items"]["anyOf"][0]
        self.assertEqual(set(note_schema["properties"]), {"id", "title", "body", "keys"})
        self.assertEqual(note_schema["required"], ["title", "body"])

    async def test_revising_a_note_replaces_the_same_file(self):
        note = await self.store.create(Note(id="", title="安装包名", body="旧结论。", keys=("包名",)))
        revised = Note(id=note.id, title="安装包名", body="官方包名是 myxagent。", keys=("包名",))
        await self.store.write(revised)
        self.assertEqual(await self.store.count(), 1)
        self.assertEqual((await self.store.read(note.id)).body, "官方包名是 myxagent。")

    async def test_retired_note_is_removed_from_search(self):
        note = await self.store.create(Note(id="", title="临时规则", body="只在旧项目中适用。", keys=("旧项目",)))
        await self.store.retire(note, [])
        self.assertEqual(await self.store.search(("旧项目",)), [])

    async def test_hand_edit_is_readable_without_sidecar(self):
        path = self.store.root / "编辑后的笔记.md"
        path.write_text("---\nid: '202612190002'\ntitle: 编辑后的笔记\nkeys: [编辑]\nupdated: 2026-12-19\n---\n\n手工编辑仍然有效。\n")
        self.assertEqual((await self.store.read("202612190002")).body, "手工编辑仍然有效。")


if __name__ == "__main__":
    unittest.main()
