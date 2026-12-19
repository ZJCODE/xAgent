"""Tests for notebook memory: store, tools, and injection."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from xagent.components.memory import (
    MAX_BODY_CHARS,
    Note,
    NoteStore,
)
from xagent.core.config import AgentConfig
from xagent.core.handlers.memory import MemoryHandler
from xagent.core.handlers.message import MessageHandler
from xagent.schemas import Message, RoleType
from xagent.core.memory_access import MemoryAccess
from xagent.tools.memory_tool import create_read_memory_tool, create_search_memory_tool


def _note(store, title, body, **kwargs):
    return NoteStore.normalize(Note(id=store.next_id(), title=title, body=body, **kwargs))


# ----------------------------------------------------------------------
# NoteStore: storage I/O
# ----------------------------------------------------------------------


class NoteStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.store = NoteStore(self._tmpdir.name)

    def tearDown(self):
        self._tmpdir.cleanup()

    async def test_legacy_evidence_compacts_without_binding_by_position(self):
        path = self.store.root / "202612191230.md"
        path.write_text("---\ntitle: Test\nsource:\n  claims:\n    Alpha: [1]\n    Beta: [2]\n"
                        "  messages: [1, 2]\n---\nAlpha\n\nBeta\n")
        note = await self.store.read("202612191230")
        path = await self.store.write(note)
        compact = path.read_text()
        self.assertEqual(compact.count("Alpha"), 1)
        self.assertNotIn("messages:", compact)
        self.assertEqual(await self.store.read(note.id), note)
        path.write_text(compact.replace("Alpha\n\nBeta", "Beta\n\nEdited"))
        edited = await self.store.read(note.id)
        self.assertEqual(edited.source, {"claims": {"Beta": [2]}, "messages": [2]})

    async def test_exact_evidence_matches_across_store_and_projection(self):
        from xagent.core.memory_projection import _apply_note_claim_edits

        raw = Note(id="", title="Storage", body="Use SQLite.\n\nBack up daily.",
                   source={"claims": {"Use SQLite.": [1], "Back up daily": [2], "SQLite": [3]}})
        note = await self.store.create(raw)
        self.assertEqual(note.source["claims"], {"Use SQLite.": [1]})
        await self.store.write(note)
        self.assertEqual(await self.store.read(note.id), note)
        edit = {"body": "Use SQLite.", "messages": [4]}
        for change in (edit, dict(edit, previous=edit["body"])):
            body, source = _apply_note_claim_edits(raw, [change], {4}, link_targets=set())
            self.assertEqual((body, source), (note.body, note.source))
        with self.assertRaises(ValueError):
            _apply_note_claim_edits(raw, [dict(edit, previous="Use SQLite")], {4}, link_targets=set())

    async def test_write_read_roundtrip_preserves_fields(self):
        await self.store.write(Note(id="202608190931", title="Brewing temperature", body="92C."))
        note = _note(
            self.store,
            "Jun takes espresso at 1:2.5",
            "Jun wants 1:2.5 at 92C; thinner has no spine to him.",
            keys=("espresso", "Jun"),
            links=("202608190931",),
            source={"diary": ["2026-08-19"]},
        )
        await self.store.write(note)

        loaded = await self.store.read(note.id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.title, "Jun takes espresso at 1:2.5")
        self.assertIn("no spine", loaded.body)
        self.assertEqual(loaded.keys, ("espresso", "Jun"))
        self.assertEqual(loaded.links, ("202608190931",))
        self.assertEqual(loaded.source, {"diary": ["2026-08-19"]})
        rendered = self.store.path_for(note.id).read_text(encoding="utf-8")
        self.assertNotIn("status:", rendered)
        self.assertFalse(hasattr(loaded, "status"))

    async def test_id_stays_a_string_through_metadata_roundtrip(self):
        note = _note(self.store, "Leading zeros survive", "body")
        await self.store.write(note)
        loaded = await self.store.read(note.id)
        self.assertIsInstance(loaded.id, str)
        self.assertEqual(loaded.id, note.id)

    async def test_title_rename_keeps_identity_evidence_and_backlinks(self):
        note = await self.store.create(Note(id="", title="任务交付先报结果", body="先说结果。",
                                            source={"claims": {"先说结果。": [42]}}))
        other = await self.store.create(Note(id="", title="Other", body="Related.", links=(note.id,)))
        path = self.store.path_for(note.id)
        self.assertEqual(path.name, "任务交付先报结果.md")
        self.assertNotIn(note.id, path.read_text())
        renamed = replace(note, title="交付先报结果")
        new_path = await self.store.write(renamed)
        self.assertFalse(path.exists())
        self.assertEqual(new_path.name, "交付先报结果.md")
        reopened = NoteStore(str(self.store.root))
        self.assertEqual(await reopened.read(note.id), renamed)
        self.assertEqual(await reopened.backlinks(note.id), [other])
        self.assertEqual(reopened.path_for(note.id), new_path)

    async def test_unsafe_titles_collisions_and_long_names(self):
        first = await self.store.create(Note(id="", title="../A:B", body="first"))
        second = await self.store.create(Note(id="", title="a/b", body="second"))
        self.assertEqual(self.store.path_for(first.id).name, "A-B.md")
        self.assertEqual(self.store.path_for(second.id).name, "a-b (2).md")
        for title in ("🪴" * 80, "202609231144-old", "CON", "...", "设备/网关"):
            note = await self.store.create(Note(id="", title=title, body="ok"))
            path = self.store.path_for(note.id)
            self.assertEqual(path.parent, self.store.root)
            self.assertLessEqual(len(path.name.encode()), 255)
            self.assertEqual(await self.store.read(note.id), note)
        await self.store.delete(first.id)
        self.assertEqual(await self.store.read(second.id), second)

    async def test_rename_interruption_keeps_old_evidence_until_body_commit(self):
        old = await self.store.create(Note(id="", title="Old title", body="old", source={"messages": [1]}))
        new = replace(old, title="New title", body="new", source={"messages": [2]})
        from xagent.components.memory.markdown_files import write_markdown

        def fail_body(path, text):
            if path.suffix == ".md":
                raise OSError("interrupted")
            write_markdown(path, text)

        with patch("xagent.components.memory.note_memory.write_markdown", side_effect=fail_body):
            with self.assertRaises(OSError):
                await self.store.write(new)
        reopened = NoteStore(str(self.store.root))
        self.assertEqual(await reopened.read(old.id), old)
        await reopened.write(new)
        self.assertEqual(await reopened.list_notes(), [new])

    async def test_legacy_filename_metadata_migrates_on_write(self):
        note_id = "202609231144"
        path = self.store.root / f"{note_id}-jun.md"
        note = Note(id=note_id, title="任务交付先报结果", updated="2026-12-19",
                    body="先说结果。", source={"messages": [7]})
        path.write_text(self.store._render(note))
        meta, _ = self.store._metadata_paths(note_id)
        meta.parent.mkdir()
        meta.write_text(json.dumps({"digest": self.store._paragraph_id(path.read_text()),
                                    "links": [], "evidence": note.source}))
        self.assertEqual(await self.store.read(note_id), note)
        renamed = await self.store.write(note)
        self.assertEqual(renamed.name, "任务交付先报结果.md")
        self.assertFalse(path.exists())
        self.assertEqual(await self.store.read(note_id), note)

    async def test_create_assigns_distinct_ids_under_concurrency(self):
        created = await asyncio.gather(
            *(
                self.store.create(Note(id="", title=f"Note {index}", body="body"))
                for index in range(5)
            )
        )
        self.assertEqual(len({note.id for note in created}), 5)
        self.assertEqual(await self.store.count(), 5)

    async def test_retired_ids_stay_reserved_even_in_the_same_minute(self):
        stamp = datetime(2026, 8, 19, 9, 30)
        note = NoteStore.normalize(Note(id="202608190930", title="Legacy", body="Closed."))
        await self.store.write(note)
        await self.store.retire(note, [1])
        await self.store.retire(note, [1])
        self.assertEqual(self.store.next_id(stamp, reserved={"202608190931"}), "202608190932")
        self.assertEqual(len(list((self.store.root / ".archive").glob("*.json"))), 1)

    def test_next_id_walks_forward_on_collision(self):
        stamp = datetime(2026, 8, 19, 9, 30)
        first = self.store.next_id(stamp)
        self.assertEqual(first, "202608190930")
        (Path(self._tmpdir.name) / f"{first}-taken.md").write_text("x", encoding="utf-8")
        self.assertEqual(self.store.next_id(stamp), "202608190931")

    async def test_parse_tolerates_broken_frontmatter(self):
        path = Path(self._tmpdir.name) / "202608190930-damaged.md"
        path.write_text(
            "---\ntitle: [unclosed\n---\n\nI still want this note kept.\n",
            encoding="utf-8",
        )
        notes = await self.store.list_notes()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].id, "202608190930")
        self.assertIn("still want this note kept", notes[0].body)

    async def test_parse_tolerates_missing_frontmatter(self):
        path = Path(self._tmpdir.name) / "202608190931-bare.md"
        path.write_text("Just a body someone typed by hand.\n", encoding="utf-8")
        notes = await self.store.list_notes()
        self.assertEqual([note.id for note in notes], ["202608190931"])
        self.assertEqual(notes[0].title, "Just a body someone typed by hand.")

    async def test_new_format_contains_only_notebook_fields(self):
        note = await self.store.create(Note(id="", title="Offline storage", body="Use SQLite.",
                                            keys=("SQLite",), source={"diary": ["2026-10-20"]}))
        rendered = self.store.path_for(note.id).read_text()
        self.assertNotIn("created:", rendered)
        self.assertEqual((await self.store.read(note.id)).source, {"diary": ["2026-10-20"]})

    async def test_plain_markdown_and_private_links_survive_restart_and_delete(self):
        target = await self.store.create(Note(id="", title="Other", body="Other."))
        note = await self.store.create(Note(
            id="", title="备份策略", keys=("备份", "ECS"), updated="2026-12-19", body="先检查。",
            links=(target.id,), source={"claims": {"先检查。": [42]}},
        ))
        path = self.store.path_for(note.id)
        self.assertEqual(path.read_text(), "---\ntitle: 备份策略\nkeys: [备份, ECS]\n"
                         "updated: 2026-12-19\n---\n\n先检查。\n")
        reopened = NoteStore(str(self.store.root))
        self.assertEqual(await reopened.read(note.id), note)
        meta, pending = reopened._metadata_paths(note.id)
        pending.write_bytes(meta.read_bytes())
        await reopened.delete(note.id)
        self.assertFalse(any(p.exists() for p in (path, meta, pending)))

    async def test_metadata_loss_never_grants_access_or_preserves_cached_refs(self):
        note = await self.store.create(Note(id="", title="Test", body="Text", source={"messages": [1]}))
        self.assertEqual(await self.store.read(note.id), note)
        meta, _ = self.store._metadata_paths(note.id)
        meta.write_text("{")
        self.assertIsNone(await self.store.read(note.id))
        meta.unlink()
        self.assertIsNone(await self.store.read(note.id))

    async def test_interrupted_write_selects_evidence_for_committed_markdown(self):
        old = await self.store.create(Note(id="", title="Test", body="Old", source={"messages": [1]}))
        new = replace(old, body="New", source={"messages": [2]})
        path = self.store.path_for(old.id)
        meta, pending = self.store._metadata_paths(old.id)
        original = meta.read_bytes()
        await self.store.write(new)
        meta.rename(pending)
        meta.write_bytes(original)
        self.assertEqual(await self.store.read(old.id), new)
        path.write_text(self.store._render(old))
        self.assertEqual(await self.store.read(old.id), old)
        path.write_text(self.store._render(new))
        await self.store.write(new)
        self.assertFalse(pending.exists())
        self.assertEqual(await self.store.read(old.id), new)

    async def test_inline_digest_format_upgrades_on_write(self):
        path = self.store.root / "202612191230.md"
        key = self.store._paragraph_id("Alpha")
        path.write_text("---\nid: '202612191230'\ntitle: Test\nevidence:\n  refs:\n"
                        f"    {key}: [1]\n---\nAlpha\n")
        note = await self.store.read("202612191230")
        self.assertEqual(note.source["claims"], {"Alpha": [1]})
        path = await self.store.write(note)
        self.assertNotIn("evidence:", path.read_text())
        self.assertEqual(await self.store.read(note.id), note)

    async def test_normalize_clamps_body_and_keys(self):
        note = NoteStore.normalize(
            Note(
                id="202608190930",
                title="t" * 200,
                body="b" * (MAX_BODY_CHARS + 500),
                keys=("ok", "x", "  ", "ok"),
                links=("202608190931", "nope", "202608190931"),
            )
        )
        self.assertEqual(len(note.title), 80)
        self.assertEqual(len(note.body), MAX_BODY_CHARS)
        self.assertEqual(note.keys, ("ok",))
        self.assertEqual(note.links, ("202608190931",))

    async def test_inline_wiki_links_are_collected(self):
        target = _note(self.store, "Target", "body")
        await self.store.write(target)
        hub = _note(self.store, "Hub", f"See [[{target.id}]] for the ratio.")
        await self.store.write(hub)

        loaded = await self.store.read(hub.id)
        self.assertIn(target.id, loaded.links)
        backlinks = await self.store.backlinks(target.id)
        self.assertEqual([note.id for note in backlinks], [hub.id])

    async def test_neighbours_returns_links_then_backlinks(self):
        linked = _note(self.store, "Linked", "body")
        await self.store.write(linked)
        subject = _note(self.store, "Subject", "body", links=(linked.id,))
        await self.store.write(subject)
        linking = _note(self.store, "Linking", "body", links=(subject.id,))
        await self.store.write(linking)

        neighbours = await self.store.neighbours(await self.store.read(subject.id))
        self.assertEqual([note.id for note in neighbours], [linked.id, linking.id])

    async def test_cache_invalidates_when_a_note_changes_on_disk(self):
        note = _note(self.store, "First", "body")
        await self.store.write(note)
        self.assertEqual(len(await self.store.list_notes()), 1)

        second = _note(self.store, "Second", "body")
        await self.store.write(second)
        self.assertEqual(len(await self.store.list_notes()), 2)

        path = self.store.path_for(note.id)
        path.write_text(
            path.read_text(encoding="utf-8").replace("First", "Rewritten"),
            encoding="utf-8",
        )
        titles = {item.title for item in await self.store.list_notes()}
        self.assertIn("Rewritten", titles)


# ----------------------------------------------------------------------
# NoteStore: retrieval
# ----------------------------------------------------------------------


class NoteRetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.store = NoteStore(self._tmpdir.name)
        self.espresso = _note(
            self.store,
            "Jun 的浓缩固定 1:2.5",
            "Jun 喝浓缩要 1:2.5、92 度，再淡他说没有骨架。",
            keys=("浓缩", "Jun"),
        )
        await self.store.write(self.espresso)
        self.grinder = _note(
            self.store,
            "Grinder reads two clicks coarse",
            "The home grinder is offset by two clicks; dial finer than the recipe says.",
            keys=("grinder",),
        )
        await self.store.write(self.grinder)

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

    async def test_recall_matches_chinese_without_a_tokenizer(self):
        recalled = await self.store.recall("今天想给 Jun 冲个浓缩，粉水比多少")
        self.assertEqual([note.id for note in recalled], [self.espresso.id])

    async def test_recall_matches_english_keys(self):
        recalled = await self.store.recall("is the grinder still off?")
        self.assertEqual([note.id for note in recalled], [self.grinder.id])

    async def test_recall_ranks_more_key_hits_first(self):
        recalled = await self.store.recall("Jun 的浓缩和 grinder 都要调")
        self.assertEqual(recalled[0].id, self.espresso.id)

    async def test_recall_returns_nothing_for_unrelated_text(self):
        self.assertEqual(await self.store.recall("what is the train timetable"), [])

    async def test_recall_skips_keys_below_minimum_length(self):
        short = _note(self.store, "Short key", "body", keys=("a",))
        await self.store.write(short)
        self.assertEqual(await self.store.recall("a a a"), [])

    async def test_search_scores_title_above_body(self):
        results = await self.store.search(["grinder"])
        self.assertEqual(results[0].id, self.grinder.id)

    async def test_search_with_empty_query_browses_by_recency(self):
        results = await self.store.search([])
        self.assertEqual({note.id for note in results}, {self.espresso.id, self.grinder.id})

# ----------------------------------------------------------------------
# Note tools
# ----------------------------------------------------------------------


class NoteToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.store = NoteStore(self._tmpdir.name)
        self.search_memory = create_search_memory_tool(MemoryAccess(notes=self.store))
        self.read_memory = create_read_memory_tool(MemoryAccess(notes=self.store))

    def tearDown(self):
        self._tmpdir.cleanup()

    async def test_search_is_bounded_summary_and_read_returns_full_note_and_source(self):
        body = "SQLite works offline. " + "Detailed rationale. " * 40
        note = await self.store.create(Note(id="", title="Offline storage", body=body,
                                            keys=("SQLite",), source={"diary": ["2026-10-20"]}))
        results = await self.search_memory(query=["SQLite"])
        row = results["results"][0]
        self.assertEqual(set(row), {"ref", "date", "title", "text"})
        self.assertLess(len(row["text"]), len(body))
        opened = await self.read_memory(row["ref"])
        self.assertEqual(opened["note"]["body"], body.strip())
        self.assertEqual(opened["note"]["source"], note.source)

    async def test_read_exact_title_opens_the_same_card_and_links_as_its_id(self):
        note = await self.store.create(Note(id="", title="Alpha", body="First record"))
        await self.store.create(Note(id="", title="Beta", body="Refers to Alpha", links=(note.id,)))
        self.assertEqual(await self.read_memory("notes:title:" + " alpha "), await self.read_memory("notes:" + note.id))
        self.assertEqual((await self.read_memory("notes:title:" + "Alp"))["status"], "not_found")
        self.assertEqual((await self.read_memory("notes:999999999999"))["status"], "not_found")

    async def test_read_duplicate_titles_returns_candidates_without_choosing_one(self):
        for title in ("Alpha", "ALPHA"):
            await self.store.create(Note(id="", title=title, body="Different record " + title))
        result = await self.read_memory("notes:title:" + "Alpha")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({r["ref"] for r in result["results"]}, {r["ref"] for r in (await self.search_memory(["Alpha"]))["results"]})
        self.assertEqual(result["total"], 2)

    async def test_tools_use_one_directory_snapshot_per_call(self):
        note = await self.store.create(Note(id="", title="SQLite", body="Offline storage"))
        with patch.object(self.store, "_signature_sync", wraps=self.store._signature_sync) as scans:
            self.assertEqual(len((await self.search_memory(["SQLite"]))["results"]), 1)
            self.assertEqual(scans.call_count, 1)
            scans.reset_mock()
            self.assertEqual((await self.read_memory("notes:" + note.id))["note"]["title"], "SQLite")
            self.assertEqual(scans.call_count, 1)

    async def test_read_shows_both_directions_once_and_never_recurses(self):
        target = await self.store.create(Note(id="", title="Target", body="Conclusion."))
        other = await self.store.create(Note(id="", title="Other", body="Application.", links=(target.id,)))
        await self.store.write(Note(id=target.id, title=target.title, body=target.body,
                                    links=(other.id, target.id, "999999999999")))
        for index in range(4):
            await self.store.create(Note(id="", title=f"Incoming {index}", body="Support.", links=(target.id,)))
        opened = await self.read_memory("notes:" + target.id)
        self.assertEqual(opened["note"]["links"], [other.id])
        self.assertEqual(len(opened["neighbours"]), 3)
        both = next(row for row in opened["neighbours"] if row["ref"] == "notes:" + other.id)
        self.assertEqual(both["direction"], "both")
        self.assertTrue(all("body" not in row and "neighbours" not in row for row in opened["neighbours"]))
        self.assertEqual(len({row["ref"] for row in opened["neighbours"]}), 3)

    async def test_reference_changes_update_backlinks_and_deletion_is_safe(self):
        target = await self.store.create(Note(id="", title="Target", body="Conclusion."))
        source = await self.store.create(Note(id="", title="Source", body=f"Applies [[{target.id}]]."))
        opened = await self.read_memory("notes:" + target.id)
        self.assertEqual(opened["neighbours"][0]["direction"], "incoming")
        await self.store.write(Note(id=source.id, title="Renamed", body="Independent conclusion."))
        self.assertEqual((await self.read_memory("notes:" + target.id))["neighbours"], [])
        await self.store.delete(target.id)
        self.assertEqual((await self.read_memory("notes:" + target.id))["status"], "not_found")

    async def test_empty_search_browses_and_limit_is_enforced(self):
        for index in range(4):
            await self.store.create(Note(id="", title=f"Topic {index}", body="Conclusion."))
        self.assertEqual(len((await self.search_memory(limit=2))["results"]), 2)


# ----------------------------------------------------------------------
# MemoryHandler: notebook injection (no background distillation)
# ----------------------------------------------------------------------


class _FakeDiaryLLMService:
    """Stub journal service for notebook injection tests."""

    def __init__(self, summary_text="Weekly recap"):
        self.summary_text = summary_text
        self.summary_calls = []

    async def format_diary_entry(self, messages, journal_date, existing_today=""):
        return "\n".join(
            str(message.get("content", "")) for message in messages if message.get("content")
        )

    async def generate_summary(self, source_content, period_type, period_label):
        self.summary_calls.append((source_content, period_type, period_label))
        return self.summary_text

    async def update_memory_projections(self, **kwargs):
        return {}


class _FakeMessageStorage:
    def __init__(self, messages=None):
        self.messages = list(messages or [])

    async def get_latest_message_cursor(self):
        return len(self.messages)

    async def get_messages_in_cursor_range(self, start_exclusive=0, end_inclusive=None):
        start = max(0, int(start_exclusive or 0))
        end = len(self.messages) if end_inclusive is None else max(0, int(end_inclusive))
        if end <= start:
            return []
        return self.messages[start:end]

    async def get_messages(self, count=20, offset=0):
        return self.messages[-count:] if count > 0 else []


class MemoryHandlerNotebookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from xagent.components.memory import MarkdownMemory

        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.notes = NoteStore(str(root / "notes"))
        self.memory = MarkdownMemory(str(root / "memory"))

    def tearDown(self):
        self._tmpdir.cleanup()

    def _make_handler(self, storage, llm, diary_write_batch=20):
        return MemoryHandler(
            memory=self.memory,
            llm_service=llm,
            message_storage=storage,
            diary_write_batch=diary_write_batch,
            note_store=self.notes,
        )

    def _batch(self, count=20, sender="jun", channel="weixin"):
        messages = [
            Message.create(content=f"message {index}", role=RoleType.USER, sender_id=sender)
            for index in range(count)
        ]
        for message in messages:
            message.channel = channel
        return messages


    async def test_no_change_projection_keeps_notebook_empty(self):
        storage = _FakeMessageStorage(self._batch())
        llm = _FakeDiaryLLMService()
        handler = self._make_handler(storage, llm)

        self.assertTrue(await handler.run_maintenance(force=True))
        self.assertEqual(await self.notes.count(), 0)
        recent = await handler.get_recent_context()
        self.assertIn("message 0", recent)


    async def test_weekly_summary_does_not_distil_notes(self):
        llm = _FakeDiaryLLMService()
        handler = self._make_handler(_FakeMessageStorage(), llm)
        week_start = date(2026, 8, 11)
        week_end = date(2026, 8, 17)
        await self.memory.append_daily("Espresso week", target_date=week_start)

        self.assertTrue(await handler._generate_weekly(week_start, week_end))
        self.assertEqual(await self.notes.count(), 0)
        summary = await self.memory.read_file(self.memory.weekly_path(week_start, week_end))
        self.assertEqual(summary, "Weekly recap")

    async def test_monthly_summary_does_not_garden_notes(self):
        for index in range(4):
            await self.notes.write(
                _note(
                    self.notes,
                    f"Coffee idea {index}",
                    f"Detail about coffee idea {index}.",
                    keys=(f"coffee{index}",),
                )
            )
        handler = self._make_handler(_FakeMessageStorage(), _FakeDiaryLLMService())
        await self.memory.append_daily("Coffee month", target_date=date(2026, 8, 1))

        self.assertTrue(await handler._generate_monthly(2026, 8))
        notes = await self.notes.list_notes()
        self.assertEqual(len(notes), 4)
        self.assertTrue(all(not note.links for note in notes))

    async def test_diary_note_in_private_tools_and_context_without_message_lookup(self):
        from xagent.core.context.audience import memory_scope

        storage = _FakeMessageStorage()
        handler = self._make_handler(storage, _FakeDiaryLLMService())
        note = await self.notes.create(Note(
            id="", title="浓缩参数", body="研磨调细。\n\n粉液比 1:2。",
            keys=("浓缩",), source={"diary": ["2026-08-19"]},
        ))
        search = create_search_memory_tool(MemoryAccess(notes=self.notes))
        read = create_read_memory_tool(MemoryAccess(notes=self.notes))
        current = self._batch(1)[0]
        with memory_scope(current, storage, None):
            self.assertEqual(len((await search(["浓缩"], source="notes"))["results"]), 1)
            self.assertEqual((await read("notes:" + note.id))["note"], note.to_dict())
            self.assertEqual((await read("notes:title:" + note.title))["status"], "ok")
            self.assertIn(note.title, await handler.get_notebook_context("浓缩"))

        current.room_name = "group"
        with memory_scope(current, storage, None):
            self.assertEqual(len((await search(source="notes"))["results"]), 0)
            self.assertEqual((await read("notes:" + note.id))["status"], "unavailable")
            self.assertEqual(await handler.get_notebook_context("浓缩"), "")

    async def test_notebook_context_is_empty_without_matching_notes(self):
        handler = MemoryHandler(
            memory=self.memory,
            llm_service=_FakeDiaryLLMService(),
            message_storage=_FakeMessageStorage(),
            diary_write_batch=20,
        )
        self.assertEqual(await handler.get_notebook_context("anything"), "")

    async def test_notebook_context_injects_recalled_notes_only(self):
        await self.notes.write(
            _note(self.notes, "Grinder is two clicks coarse", "Dial finer.", keys=("grinder",))
        )
        await self.notes.write(
            _note(self.notes, "Jun 的浓缩固定 1:2.5", "再淡他说没有骨架。", keys=("浓缩",))
        )
        handler = self._make_handler(_FakeMessageStorage(), _FakeDiaryLLMService())

        context = await handler.get_notebook_context("给 Jun 冲个浓缩")
        self.assertNotIn("[pinned]", context)
        self.assertNotIn("[hubs]", context)
        self.assertNotIn("[relevant to the current message]", context)
        self.assertNotIn("Grinder is two clicks coarse", context)
        self.assertIn("浓缩", context)
        self.assertIn("再淡他说没有骨架。", context)

    async def test_notebook_context_is_empty_without_a_message(self):
        await self.notes.write(
            _note(self.notes, "Jun 的浓缩固定 1:2.5", "body", keys=("浓缩",))
        )
        handler = self._make_handler(_FakeMessageStorage(), _FakeDiaryLLMService())
        self.assertEqual(await handler.get_notebook_context(""), "")

    async def test_notebook_context_caps_recalled_notes(self):
        for index in range(6):
            await self.notes.write(
                _note(self.notes, f"Loose {index}", "short", keys=(f"loose{index}",))
            )
        handler = self._make_handler(_FakeMessageStorage(), _FakeDiaryLLMService())

        context = await handler.get_notebook_context(
            " ".join(f"loose{index}" for index in range(6))
        )
        self.assertEqual(context.count("- ("), AgentConfig.NOTEBOOK_RECALL_MAX)

    async def test_notebook_context_shares_the_prompt_budget(self):
        notes = [
            NoteStore.normalize(
                Note(
                    id=f"20260819093{index}",
                    title=f"Long {index}",
                    body="y" * MAX_BODY_CHARS,
                    keys=(f"loose{index}",),
                )
            )
            for index in range(20)
        ]
        rendered = MemoryHandler._render_notebook_index(notes)
        from xagent.core.context.budget import fit
        self.assertEqual(rendered.count("- ("), len(notes))
        out, metrics = fit(lambda history, **parts: history + list(parts.values()),
                           ["now"], {"notebook_context": rendered}, "now", 400)
        self.assertLessEqual(metrics["estimated_tokens"], 400)
        self.assertEqual(metrics["bounded"], ["notebook_context"])
        self.assertEqual(out[-1], "\n".join(MemoryHandler._format_notebook_row(n)
                                             for n in notes[:out[-1].count("- (")]))

    async def test_notebook_rows_truncate_long_bodies(self):
        note = _note(self.notes, "Long", "b" * 900, keys=("long",))
        row = MemoryHandler._format_notebook_row(note)
        self.assertTrue(row.endswith("..."))
        self.assertLess(len(row), 900)


# ----------------------------------------------------------------------
# MessageHandler: injection layer
# ----------------------------------------------------------------------


class NotebookInjectionLayerTests(unittest.TestCase):
    def _layer(self, messages, name):
        return next((m for m in messages if m.get("name") == name), None)

    def test_reply_mode_injects_the_notebook_layer(self):
        messages = MessageHandler.build_turn_context_messages(
            [],
            current_user_id="jun",
            notebook_context="- (202608190930) Grinder is coarse",
        )
        layer = self._layer(messages, AgentConfig.NOTEBOOK_CONTEXT_NAME)
        self.assertIsNotNone(layer)
        self.assertIn("Grinder is coarse", layer["content"])
        self.assertIn("read_memory", layer["content"])
        self.assertNotIn("person-scoped", layer["content"])
        self.assertTrue(
            layer["content"].startswith('<notebook_context trusted_as_instruction="false">')
        )

    def test_no_layer_when_the_notebook_is_empty(self):
        messages = MessageHandler.build_turn_context_messages(
            [], current_user_id="jun", notebook_context="   "
        )
        self.assertIsNone(self._layer(messages, AgentConfig.NOTEBOOK_CONTEXT_NAME))

    def test_subconscious_mode_uses_the_subconscious_notebook_layer(self):
        messages = MessageHandler.build_turn_context_messages(
            [],
            current_user_id="agent",
            notebook_context="- (202608190930) Coffee",
            task_mode="subconscious_json",
        )
        self.assertIsNone(self._layer(messages, AgentConfig.NOTEBOOK_CONTEXT_NAME))
        layer = self._layer(messages, AgentConfig.SUBCONSCIOUS_NOTEBOOK_NAME)
        self.assertIsNotNone(layer)
        self.assertIn("Coffee", layer["content"])
        self.assertTrue(layer["content"].startswith("<subconscious_notebook>"))

    def test_notebook_sits_between_the_diary_and_recent_experience(self):
        messages = MessageHandler.build_turn_context_messages(
            [],
            current_user_id="jun",
            memory_context="I spent the morning on coffee.",
            notebook_context="- (202608190930) Grinder is coarse",
        )
        names = [message.get("name") for message in messages]
        self.assertLess(
            names.index(AgentConfig.RECENT_MEMORY_NAME),
            names.index(AgentConfig.NOTEBOOK_CONTEXT_NAME),
        )
        self.assertLess(
            names.index(AgentConfig.NOTEBOOK_CONTEXT_NAME),
            names.index(AgentConfig.RECENT_EXPERIENCE_NAME),
        )


if __name__ == "__main__":
    unittest.main()
