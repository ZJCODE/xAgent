"""Original experience evidence, projection boundaries, and restart-safe writes."""

import asyncio
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from xagent.components.memory import MarkdownMemory, Note, RelationshipCard
from xagent.components.message import MessageStorage
from xagent.core.handlers.memory import MemoryHandler
from xagent.core.journal import JournalLLMService, ProjectionRejected
from xagent.schemas import Message, RoleType


class ProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.memory = MarkdownMemory(str(self.root / "memory"))
        self.storage = MessageStorage(str(self.root / "messages.sqlite3"))
        self.llm = AsyncMock()
        self.llm.format_diary_entry.return_value = "Alice asked me to lead with conclusions. For the offline project, we chose SQLite because it needs no server."
        self.llm.update_memory_projections.return_value = {}
        self.handler = self.make_handler()

    def tearDown(self):
        self.directory.cleanup()

    def make_handler(self):
        return MemoryHandler(memory=self.memory, llm_service=self.llm,
                             message_storage=self.storage, diary_write_batch=20)

    async def message(self, content="Choose SQLite for the offline project.", sender="alice", name="Alice", room=None):
        await self.storage.add_messages(Message(
            content=content, role=RoleType.USER, sender_id=sender, channel="api",
            metadata={"sender_name": name}, room_name=room,
        ))

    @staticmethod
    def note(title="Offline storage", body="Use SQLite for this offline project because no server is available.", messages=None, previous=None, **kwargs):
        claim = {"body": body, "messages": [1] if messages is None else messages}
        if previous is not None:
            claim["previous"] = previous
        return {"title": title, "claims": [claim], "keys": ["offline", "SQLite"], "links": [], **kwargs}

    async def test_repair_reuses_rejected_text_and_preserves_valid_siblings(self):
        await self.message()
        valid = self.note()
        raw = json.dumps({"relationships": {}, "notes": [valid, {"title": "Missing claim"}]})
        self.llm.update_memory_projections.side_effect = [
            ProjectionRejected("notes[1] requires claims", raw),
            {"notes": [self.note(title="Missing claim", body="Back up SQLite.")]},
        ]
        await self.handler.run_maintenance(force=True)
        repair = self.llm.update_memory_projections.call_args.kwargs
        self.assertEqual(repair["rejected_draft"], raw)
        self.assertIn("requires claims", repair["correction"])
        self.assertEqual({n.title for n in await self.handler.note_store.list_notes()},
                         {"Offline storage", "Missing claim"})
        self.assertFalse(self.handler.projector._load().get("deferred"))

    async def test_oversized_merge_preserves_original_and_defers_without_continuation(self):
        await self.message()
        old = await self.handler.note_store.create(Note(
            id="", title="Offline storage", body="x" * 1990, keys=("SQLite", "offline"),
            source={"diary": ["2025-01-01"]}))
        self.llm.update_memory_projections.return_value = {"notes": [self.note(id=old.id)]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(self.llm.update_memory_projections.await_count, 2)
        self.assertEqual((await self.handler.note_store.read(old.id)).body, old.body)
        self.assertEqual(await self.handler.note_store.count(), 1)
        self.assertTrue(self.handler.projector._load()["deferred"])

    async def test_persistent_repair_resumes_once_after_restart(self):
        await self.message()
        self.llm.update_memory_projections.side_effect = [
            ProjectionRejected("bad JSON", "private draft password=abc123"),
            ProjectionRejected("bad JSON", "private draft password=abc123"),
            {"notes": [self.note()]},
        ]
        await self.handler.run_maintenance(force=True)
        state = self.handler.projector._load()
        self.assertEqual(state["cursor"], 1)
        self.assertNotIn("abc123", str(state))
        self.assertEqual(await self.handler.note_store.count(), 0)
        status = await self.handler.get_maintenance_status()
        self.assertEqual(status["projection"]["retry_waiting"], 1)
        self.assertNotIn("private draft", str(status))
        fresh = self.make_handler().projector
        await fresh.project_messages(1, self.storage, 20, {})
        self.assertEqual(self.llm.update_memory_projections.await_count, 2)
        with patch("xagent.core.memory_projection.time.time", return_value=state["deferred"][0]["retry_at"] + 1):
            await fresh.project_messages(1, self.storage, 20, {})
            await fresh.project_messages(1, self.storage, 20, {})
        self.assertEqual(self.llm.update_memory_projections.await_count, 3)
        self.assertFalse(fresh._load().get("deferred"))
        self.assertEqual(await fresh.notes.count(), 1)

    async def test_unresolved_sibling_survives_new_cursor_without_replaying_old_changes(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(), self.note(title="Unsupported", messages=[999])]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 1)
        await self.message("Later correction")
        self.llm.update_memory_projections.return_value = {}
        await self.handler.run_maintenance(force=True)
        report = (await self.handler.get_maintenance_status())["projection"]
        self.assertEqual(report["cursor"], 2)
        self.assertEqual(report["review_batches"], 1)
        self.assertEqual(report["retry_waiting"], 0)

    async def test_retry_outage_and_failed_delayed_repair_keep_draft_and_valid_note(self):
        await self.message()
        change = {"notes": [self.note(), self.note(title="Long draft", body="y" * 2001)]}
        self.llm.update_memory_projections.side_effect = [change, RuntimeError("offline"), {}]
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 1)
        state = self.handler.projector._load()
        batch, = state["deferred"]
        self.assertIn("Long draft", batch["draft"])
        with patch("xagent.core.memory_projection.time.time", return_value=batch["retry_at"] + 1):
            await self.handler.projector.project_messages(1, self.storage, 20, {})
            await self.handler.projector.project_messages(1, self.storage, 20, {})
        self.assertEqual(self.llm.update_memory_projections.await_count, 3)
        self.assertIsNone(self.handler.projector._load()["deferred"][0]["retry_at"])
        self.assertEqual((await self.handler.get_maintenance_status())["projection"]["review_batches"], 1)

    async def test_missing_source_prevents_deferred_replay(self):
        await self.message()
        self.llm.update_memory_projections.side_effect = ProjectionRejected("rejected", "draft")
        await self.handler.run_maintenance(force=True)
        batch, = self.handler.projector._load()["deferred"]
        with self.storage._connect() as db:
            db.execute("DELETE FROM messages")
        with patch("xagent.core.memory_projection.time.time", return_value=batch["retry_at"] + 1):
            await self.handler.projector.project_messages(1, self.storage, 20, {})
        self.assertEqual(self.llm.update_memory_projections.await_count, 2)
        self.assertIsNone(self.handler.projector._load()["deferred"][0]["retry_at"])

    async def test_failed_batch_and_successful_sibling_share_crash_boundary(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(), self.note(title="Invalid", messages=[888])]}
        with patch.object(self.handler.note_store, "write", side_effect=OSError("disk")):
            await self.handler.run_maintenance(force=True)
        fresh = self.make_handler().projector
        state = fresh._load()
        self.assertEqual(state["cursor"], 0)
        self.assertEqual(len(state["deferred"]), 1)
        await fresh.project_messages(1, self.storage, 20, {})
        self.assertEqual(fresh._load()["cursor"], 1)
        self.assertEqual(len(fresh._load()["deferred"]), 1)
        self.assertEqual(await fresh.notes.count(), 1)
        self.assertEqual(self.llm.update_memory_projections.await_count, 2)

    async def test_one_call_after_commit_separates_person_from_topic_and_assigns_sources(self):
        await self.message("Lead with conclusions. We chose SQLite for offline use.")

        async def project(**kwargs):
            self.assertEqual(kwargs["messages"][0]["person"], "api:alice")
            self.assertEqual(self.handler._read_state_sync(), 1)
            self.assertEqual(kwargs["participants"][0]["key"], "api:alice")
            return {"relationships": {"api:alice": {"body": "Alice prefers that I lead with conclusions.", "messages": [1]}},
                    "notes": [self.note()]}

        self.llm.update_memory_projections.side_effect = project
        self.assertTrue(await self.handler.run_maintenance(force=True))
        self.llm.update_memory_projections.assert_awaited_once()
        card = await self.handler.relationship_store.read_card("api:alice")
        notes = await self.handler.note_store.list_notes()
        self.assertNotIn("messages:", self.handler.relationship_store.card_path(card.key).read_text())
        self.assertEqual(notes[0].source["messages"], [1])
        self.assertNotIn("Alice", notes[0].body)
        self.assertNotIn("created", notes[0].to_dict())
        self.assertNotIn("source_diary_dates", self.handler.relationship_store.card_path(card.key).read_text())

    async def test_empty_diary_and_bound_account_share_only_the_primary_card(self):
        from xagent.components.memory import RelationshipStore
        store = self.handler.relationship_store
        (store.root / "bindings.yaml").write_text('"api:jun-web": "weixin:jun"\n')
        store = RelationshipStore(str(store.root))
        self.handler.relationship_store = self.handler.projector.relationships = store
        self.llm.format_diary_entry.return_value = ""
        self.llm.update_memory_projections.return_value = {"relationships": {
            "weixin:jun": {"body": "Jun is from Zhejiang.", "messages": [1]}}}
        await self.message("I am from Zhejiang.", sender="jun-web", name="Jun")
        await self.handler.run_maintenance(force=True)
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        self.assertEqual((await store.read_card("api:jun-web")).key, "weixin:jun")
        self.assertEqual((await store.read_card("weixin:jun")).body, "Jun is from Zhejiang.")
        self.assertIsNone(await store.read_card("api:unbound"))
        self.assertEqual(len(await store.read_cards(["api:jun-web", "weixin:jun"])), 1)

    async def test_local_corrections_preserve_other_claims_and_their_sources_after_restart(self):
        self.llm.format_diary_entry.return_value = ""
        short, boat, revised = "Alice likes short instructions.", "Alice fears boats.", "Alice enjoys boats."
        resolution, format_hint = "Scan photos at 300 dpi.", "Use PNG for scans."
        await self.message("Keep instructions short. For photo scans use 300 dpi.")
        await self.message("Boats scare me. Save the scans as PNG.")
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": short + "\n\n" + boat, "messages": [1, 2]}},
            "notes": [{"title": "Photo scans", "keys": ["scan"], "claims": [
                {"body": resolution, "messages": [1]}, {"body": format_hint, "messages": [2]},
            ]}],
        }
        await self.handler.run_maintenance(force=True)
        original, = await self.handler.note_store.list_notes()
        before = await self.handler.relationship_store.read_card("api:alice")
        self.assertIn(boat, before.body)
        self.handler = self.make_handler()
        await self.message("I meant my friend fears boats. I enjoy them. Use TIFF for scans now.")
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": short + "\n\n" + revised, "messages": [3]}},
            "notes": [{"id": original.id, "title": original.title, "claims": [
                {"previous": format_hint, "body": "Use TIFF for scans.", "messages": [3]},
            ]}],
        }
        await self.handler.run_maintenance(force=True)
        self.assertFalse(self.memory.daily_path(date.today()).exists())
        card = await self.handler.relationship_store.read_card("api:alice")
        note = await self.handler.note_store.read(original.id)
        self.assertEqual(card.body, short + "\n\n" + revised)
        self.assertNotIn(boat, card.body)
        self.assertEqual(note.source, {"messages": [1, 3], "claims": {resolution: [1], "Use TIFF for scans.": [3]}})
        self.assertEqual(note.keys, ("scan",))

        await self.message("Forget my instruction length preference.")
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": revised, "messages": [4]}},
        }
        await self.handler.run_maintenance(force=True)
        self.assertEqual((await self.handler.relationship_store.read_card("api:alice")).body, revised)

    async def test_portrait_requires_current_speaker_and_rejects_stale_or_partial_edits(self):
        store = self.handler.relationship_store
        await store.write_card(RelationshipCard("api:alice", "Original."))
        original = await store.read_card("api:alice")
        await self.message("Earlier")
        await self.handler.run_maintenance(force=True)
        for refs in ([1], [999], [], [True], [11]):
            await self.message("Alice speaks")
            await self.message("Bob speaks", sender="bob", name="Bob")
            self.llm.update_memory_projections.return_value = {"relationships": {
                "api:alice": {"body": "Wrong", "messages": refs}}}
            await self.handler.run_maintenance(force=True)
            self.assertIn("projection_error", self.handler._last_maintenance)
            self.assertEqual(await store.read_card("api:alice"), original)

    async def test_pending_legacy_claims_replay_as_prose_across_upgrade_and_restart(self):
        projector = self.handler.projector
        record = {"key": "api:alice", "body": "Old claim.", "source": {"claims": {"Old claim.": [7]}}}
        pending = {"cursor": 7, "notes": [], "relationships": [record]}
        store = self.handler.relationship_store
        await projector._apply_pending({"cursor": 0, "pending": pending})
        old = await store.read_card("api:alice")
        await projector._apply_pending({"cursor": 0, "pending": pending})
        self.assertEqual(await store.read_card("api:alice"), old)

        record = {"key": old.key, "claims": [{"id": "old", "body": "New claim.", "messages": [8]}]}
        pending = {"cursor": 8, "notes": [], "relationships": [record]}
        await projector._save({"cursor": 7, "pending": pending})
        restarted = self.make_handler().projector
        await restarted.project_messages(8, self.storage, 20, {})
        recovered = await store.read_card(old.key)
        self.assertEqual(recovered.body, "New claim.")
        self.assertNotIn("claims:", store.card_path(old.key).read_text())
        self.assertIsNone(json.loads(projector.path.read_text())["pending"])

    async def test_concurrent_rewording_refreshes_portrait_before_deletion(self):
        from xagent.components.memory import RelationshipCard

        store = self.handler.relationship_store
        key = "api:alice"
        await store.write_card(RelationshipCard(key, body="Tea."))
        await self.message("Correction about tea.")
        snapshots = []

        async def propose(**inputs):
            snapshots.append(inputs["existing_cards"][key])
            if len(snapshots) == 1:
                await store.write_card(RelationshipCard(key, body="Green tea."))
            return {"relationships": {key: {"body": None, "messages": [1]}}}

        self.llm.update_memory_projections.side_effect = propose
        await self.handler.run_maintenance(force=True)
        self.assertEqual(snapshots, ["Tea.", "Green tea."])
        self.assertIsNone(await store.read_card(key))

    async def test_one_valid_claim_cannot_lend_its_evidence_to_another(self):
        await self.message("I work nights.")
        await self.message("I love boats.", sender="bob", name="Bob")
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": "Alice loves boats.", "messages": [2]}},
            "notes": [{"title": "Boat notes", "claims": [
                {"body": "A supported claim.", "messages": [2]},
                {"body": "An unsupported claim.", "messages": [999]},
            ]}],
        }
        await self.handler.run_maintenance(force=True)
        self.assertEqual(self.llm.update_memory_projections.await_count, 2)
        self.assertIsNone(await self.handler.relationship_store.read_card("api:alice"))
        self.assertEqual(await self.handler.note_store.count(), 0)

    async def test_revision_cannot_reuse_history_from_a_sibling_claim(self):
        await self.message("Use SQLite in offline mode.")
        await self.message("Take daily backups.")
        self.llm.update_memory_projections.return_value = {"notes": [{
            "title": "SQLite", "claims": [
                {"body": "Use SQLite offline.", "messages": [1]},
                {"body": "Take daily backups.", "messages": [2]},
            ],
        }]}
        await self.handler.run_maintenance(force=True)
        note, = await self.handler.note_store.list_notes()
        await self.message("Change SQLite backups to hourly.")
        self.llm.update_memory_projections.return_value = {"notes": [{
            "id": note.id, "title": note.title, "claims": [
                {"previous": "Take daily backups.", "body": "Take hourly backups.", "messages": [1, 3]},
            ],
        }]}
        await self.handler.run_maintenance(force=True)
        self.assertIn("same judgment", self.handler._last_maintenance["projection_error"])
        self.assertEqual(await self.handler.note_store.read(note.id), note)
        supplied, = self.llm.update_memory_projections.call_args.kwargs["existing_notes"]
        self.assertEqual(supplied["claims"], [
            {"body": "Use SQLite offline.", "messages": [1]}, {"body": "Take daily backups.", "messages": [2]},
        ])

    async def test_legacy_document_citations_remain_unassigned_during_incremental_edits(self):
        from xagent.components.memory import RelationshipCard

        legacy = "Likes photos.\n\nPrefers postcards."
        await self.handler.relationship_store.write_card(RelationshipCard(
            key="api:alice", body=legacy,
        ))
        old_note = await self.handler.note_store.create(Note(
            id="", title="Scan settings", body=legacy, keys=("scan",), source={"diary": ["2025-11-01"]},
        ))
        await self.message("I prefer prints now. For the scan use TIFF.")
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": "Likes photos. Prefers prints.", "messages": [1]}},
            "notes": [{"id": old_note.id, "title": old_note.title, "claims": [
                {"body": "Use TIFF.", "messages": [1]},
            ]}],
        }
        await self.handler.run_maintenance(force=True)
        card = await self.handler.relationship_store.read_card("api:alice")
        self.assertEqual(card.body, "Likes photos. Prefers prints.")
        note = await self.handler.note_store.read(old_note.id)
        self.assertEqual(note.source["diary"], ["2025-11-01"])
        self.assertEqual(note.source["claims"], {"Use TIFF.": [1]})

    async def test_updating_legacy_prose_strips_old_metadata(self):
        from xagent.components.memory.markdown_files import split_frontmatter

        key = "api:alice"
        path = self.handler.relationship_store.card_path(key)
        path.parent.mkdir(parents=True)
        path.write_text("---\nkey: api:alice\nsource:\n  claims:\n    Old name.: [9]\n"
                        "    Likes tea.: [10]\n  messages: [9, 10]\n---\n\nOld name.\n\nLikes tea!\n")
        await self.message("Please call me Alice.")
        observed = []

        async def change_name(**inputs):
            observed.append(inputs["existing_cards"][key])
            return {"relationships": {key: {"body": "Call her Alice. Likes tea!", "messages": [1]}}}

        self.llm.update_memory_projections.side_effect = change_name
        await self.handler.run_maintenance(force=True)
        meta, prose = split_frontmatter(path.read_text(), "Relationship")
        self.assertEqual(observed, ["Old name.\n\nLikes tea!"])
        self.assertEqual(prose, "Call her Alice. Likes tea!")
        self.assertEqual(set(meta), {"key", "name", "updated"})

    async def test_no_change_experiences_create_no_long_term_records(self):
        for diary in ("Alice sent a greeting.", "Alice tested with 123.",
                      "The display was temporarily offline.", "I gave an ordinary explanation of HTTP."):
            self.llm.format_diary_entry.return_value = diary
            await self.message(diary)
            self.assertTrue(await self.handler.run_maintenance(force=True))
        self.assertEqual(await self.handler.note_store.count(), 0)
        self.assertEqual(await self.handler.relationship_store.list_keys(), [])
        self.assertEqual(self.llm.update_memory_projections.await_count, 4)

    async def test_identical_confirmation_preserves_ids_dates_and_bytes(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {
            "relationships": {"api:alice": {"body": "Alice prefers conclusions first.", "messages": [1]}}, "notes": [self.note()],
        }
        await self.handler.run_maintenance(force=True)
        note = (await self.handler.note_store.list_notes())[0]
        note_path = self.handler.note_store.path_for(note.id)
        card_path = self.handler.relationship_store.card_path("api:alice")
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (note_path, card_path)]
        self.llm.update_memory_projections.return_value["notes"][0]["id"] = note.id
        self.llm.update_memory_projections.return_value["notes"][0]["keys"] = ["SQLite", "OFFLINE"]
        self.llm.update_memory_projections.return_value["relationships"]["api:alice"]["messages"] = [2]
        self.llm.update_memory_projections.return_value["notes"][0]["claims"][0]["messages"] = [2]
        await self.message("I confirm the same decision.")
        await self.handler.run_maintenance(force=True)
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in (note_path, card_path)], before)
        self.assertEqual(await self.handler.note_store.count(), 1)

    async def test_same_evidence_and_text_under_two_titles_writes_once(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(), self.note(title="Use a local SQLite file"),
        ]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 1)
        self.assertEqual(self.llm.update_memory_projections.await_count, 1)

    async def test_numbered_continuation_gets_a_distinct_decision_on_repair(self):
        await self.message()
        original = await self.handler.note_store.create(Note(
            id="", title="Offline storage", body="Use SQLite.", keys=("SQLite",)))
        self.llm.update_memory_projections.side_effect = [
            {"notes": [self.note(title="Offline storage (2)（3）", body="Back up daily.")]},
            {"notes": [self.note(title="Back up SQLite daily", body="Back up daily.")]},
        ]
        await self.handler.run_maintenance(force=True)
        self.assertIn("Numbered continuations", self.llm.update_memory_projections.call_args.kwargs["correction"])
        self.assertEqual(await self.handler.note_store.read(original.id), original)
        self.assertEqual({n.title for n in await self.handler.note_store.list_notes()},
                         {"Offline storage", "Back up SQLite daily"})

    async def test_conflicting_creation_requires_explicit_edit_not_overwrite(self):
        await self.message()
        old = await self.handler.note_store.create(Note(
            id="", title="Offline storage", body="Use SQLite.", keys=("SQLite",)))
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(title="OFFLINE STORAGE", body="Use a new database.")]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.list_notes(), [old])
        self.assertIn("title already exists", self.handler._last_maintenance["projection_error"])

    async def test_topic_candidates_keep_different_conclusions_and_include_one_hop(self):
        original = await self.handler.note_store.create(Note(
            id="", title="Offline storage", body="SQLite needs no server.", keys=("SQLite",)))
        application = await self.handler.note_store.create(Note(
            id="", title="Local installation", body="Depends on the chosen embedded engine.", links=(original.id,)))
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note("Offline backups", "SQLite needs regular local backups.", links=[original.id]),
        ]}
        await self.message()
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 3)
        inputs = self.llm.update_memory_projections.call_args.kwargs
        self.assertEqual(inputs["existing_notes"][0]["id"], original.id)
        self.assertEqual(inputs["related_notes"][0]["id"], application.id)
        self.assertEqual(len(await self.handler.note_store.backlinks(original.id)), 2)

    async def test_correction_keeps_note_id_and_explicitly_retained_evidence(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [self.note()]}
        with patch("xagent.core.handlers.memory.date") as clock:
            clock.today.return_value = date(2026, 10, 1)
            await self.handler.run_maintenance(force=True)
        original = (await self.handler.note_store.list_notes())[0]
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(body="SQLite is still appropriate; use WAL for concurrent readers.", id=original.id, previous=original.body, messages=[1, 2])]}
        await self.message("A new SQLite constraint.")
        with patch("xagent.core.handlers.memory.date") as clock:
            clock.today.return_value = date(2026, 10, 2)
            await self.handler.run_maintenance(force=True)
        current = await self.handler.note_store.read(original.id)
        self.assertIn("WAL", current.body)
        self.assertEqual(current.updated, date.today().isoformat())
        self.assertEqual(current.source, {"messages": [1, 2], "claims": {current.body: [1, 2]}})

    async def test_one_hop_summary_is_not_permission_to_overwrite_that_note(self):
        base = await self.handler.note_store.create(Note(
            id="", title="Offline storage", body="Use SQLite.", keys=("SQLite",)))
        neighbour = await self.handler.note_store.create(Note(
            id="", title="Installation", body="Preserve this complete explanation.", links=(base.id,)))
        await self.message()
        self.llm.update_memory_projections.return_value = {
            "notes": [self.note(id=neighbour.id, body="An uninformed rewrite.")]}
        await self.handler.run_maintenance(force=True)
        self.assertIn("projection_error", self.handler._last_maintenance)
        self.assertEqual((await self.handler.note_store.read(neighbour.id)).body, neighbour.body)

    async def test_source_budget_splits_large_message_batches_without_dropping_records(self):
        first, second = "第一段经历。" * 30, "第二段经历。" * 30
        await self.message(first)
        await self.message(second)
        self.handler.projector.source_chars = 260
        await self.handler.run_maintenance(force=True)
        await self.handler.run_maintenance(force=True)
        batches = [call.kwargs["messages"] for call in self.llm.update_memory_projections.call_args_list]
        self.assertEqual(len(batches), 2)
        self.assertEqual([r["id"] for r in batches[0]], [1])
        self.assertIn(first, batches[0][0]["content"])
        self.assertEqual([r["id"] for r in batches[1]], [2])
        self.assertIn(second, batches[1][0]["content"])

    async def test_result_must_be_saved_before_any_projection_file_changes(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [self.note()]}
        save = self.handler.projector._save

        async def fail_result(state):
            if state["pending"]:
                raise OSError("cannot save generated result")
            await save(state)

        with patch.object(self.handler.projector, "_save", side_effect=fail_result):
            self.assertTrue(await self.handler.run_maintenance(force=True))
        self.assertEqual(await self.handler.note_store.count(), 0)
        self.assertIn("projection_error", self.handler._last_maintenance)
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 1)

    async def test_generation_failure_does_not_block_new_diary_and_is_retried(self):
        await self.message()
        self.llm.update_memory_projections.side_effect = RuntimeError("model unavailable")
        self.assertTrue(await self.handler.run_maintenance(force=True))
        await self.message("A second experience.")
        self.assertTrue(await self.handler.run_maintenance(force=True))
        before = self.memory.daily_path(date.today()).read_bytes()
        self.llm.update_memory_projections.side_effect = None
        self.llm.update_memory_projections.return_value = {"notes": [self.note()]}
        self.handler = self.make_handler()
        self.assertFalse(await self.handler.run_maintenance(force=True))
        self.assertEqual(await self.handler.note_store.count(), 1)
        self.assertEqual(self.memory.daily_path(date.today()).read_bytes(), before)
        self.assertEqual(self.llm.format_diary_entry.await_count, 2)
        self.assertEqual(self.llm.update_memory_projections.await_count, 3)

    async def test_partial_writes_resume_same_ids_without_regeneration(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [
            self.note(), self.note("Offline backups", "Keep local backups of SQLite.")]}
        write = self.handler.note_store.write
        calls = 0

        async def fail_second(note):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk interrupted")
            return await write(note)

        with patch.object(self.handler.note_store, "write", side_effect=fail_second):
            self.assertTrue(await self.handler.run_maintenance(force=True))
        state = json.loads(self.handler.projector.path.read_text())
        assigned = {row["id"] for row in state["pending"]["notes"]}
        self.assertEqual(await self.handler.note_store.count(), 1)
        self.handler = self.make_handler()
        await self.handler.run_maintenance(force=True)
        self.assertEqual({n.id for n in await self.handler.note_store.list_notes()}, assigned)
        self.llm.update_memory_projections.assert_awaited_once()
        self.llm.format_diary_entry.assert_awaited_once()
        self.assertIsNone(json.loads(self.handler.projector.path.read_text())["pending"])

    async def test_cancelled_application_drains_writes_then_restart_does_not_regenerate(self):
        await self.message()
        self.llm.update_memory_projections.return_value = {"notes": [self.note()]}
        started, release = asyncio.Event(), asyncio.Event()
        write = self.handler.note_store.write

        async def delayed(note):
            started.set()
            await release.wait()
            return await write(note)

        with patch.object(self.handler.note_store, "write", side_effect=delayed):
            task = asyncio.create_task(self.handler.run_maintenance(force=True))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.handler = self.make_handler()
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await self.handler.note_store.count(), 1)
        self.llm.update_memory_projections.assert_awaited_once()

    async def test_uncommitted_diary_bytes_are_never_projected(self):
        await self.message()
        with patch.object(self.handler, "_commit_processed_message_id", AsyncMock(return_value=False)):
            self.assertFalse(await self.handler.run_maintenance(force=True))
        self.llm.update_memory_projections.assert_not_awaited()
        await self.handler.recover_pending_commit()
        await self.handler.run_maintenance(force=True)
        self.llm.update_memory_projections.assert_awaited_once()

    async def test_ambiguous_names_do_not_merge_people_in_group_or_private_context(self):
        await self.message(sender="first_id", name="Alex", room="Team")
        await self.message(sender="second_id", name="Alex")
        self.llm.format_diary_entry.return_value = "Alex prefers concise answers."
        await self.handler.run_maintenance(force=True)
        self.assertEqual({p["key"] for p in self.llm.update_memory_projections.call_args.kwargs["participants"]}, {"api:first_id", "api:second_id"})
        self.assertEqual(await self.handler.relationship_store.list_keys(), [])

    async def test_rename_keeps_identity_for_backlogged_diary(self):
        await self.message(sender="person_id", name="Alice")
        self.llm.update_memory_projections.side_effect = RuntimeError("offline")
        await self.handler.run_maintenance(force=True)
        await self.message(sender="person_id", name="Alicia")
        self.llm.update_memory_projections.side_effect = None
        self.llm.update_memory_projections.return_value = {"relationships": {"api:person_id": {"body": "Alice prefers conclusions first.", "messages": [2]}}}
        await self.handler.run_maintenance(force=True)
        card = await self.handler.relationship_store.read_card("api:person_id")
        self.assertEqual(card.display_name, "Alicia")

    async def test_invalid_model_data_cannot_write_unknown_people_or_records_and_never_blocks_cursor(self):
        invalid_payloads = (
            lambda msg_id: {"relationships": {"api:other": {"body": "Invented.", "messages": [msg_id]}}},
            lambda msg_id: {"relationships": {"api:alice": {"body": "Not valid without messages"}}},
            lambda msg_id: {"relationships": {"api:alice": {"body": "claims:\n- id: forged", "messages": [msg_id]}}},
            lambda msg_id: {"relationships": {"api:alice": {"body": "<NO_ENTRY>", "messages": [msg_id]}}},
            lambda msg_id: {"notes": [self.note(id="202601010001", messages=[msg_id])]},
            lambda msg_id: {"notes": [self.note(body="x" * 2001, messages=[msg_id])]},
            lambda msg_id: {"notes": [{"body": None, "messages": [msg_id]}]},
        )
        for index, make_changes in enumerate(invalid_payloads, start=1):
            with self.subTest(index=index):
                await self.message(f"Message {index}")
                self.llm.update_memory_projections.return_value = make_changes(index)
                await self.handler.run_maintenance(force=True)
                self.assertEqual(await self.handler.note_store.count(), 0)
                self.assertEqual(await self.handler.relationship_store.list_keys(), [])
                self.assertIn("projection_error", self.handler._last_maintenance)
                state = json.loads(self.handler.projector.path.read_text(encoding="utf-8"))
                self.assertEqual(state["cursor"], index)

    async def test_removals_and_invalid_references_do_not_resurrect_records(self):
        await self.message()
        target = await self.handler.note_store.create(Note(
            id="", title="SQLite", body="Old constraint.", keys=("SQLite",)))
        self.llm.update_memory_projections.return_value = {"notes": [
            {"id": target.id, "body": None, "messages": [1]},
            self.note(body=f"New conclusion; old reference [[{target.id}]] is obsolete.",
                      links=[target.id, "999999999999"]),
        ]}
        await self.handler.run_maintenance(force=True)
        self.assertIsNone(await self.handler.note_store.read(target.id))
        current = (await self.handler.note_store.list_notes())[0]
        self.assertEqual(current.links, ())
        self.assertNotIn("[[", current.body)

    async def test_retirement_archives_original_and_exits_all_active_views(self):
        store = self.handler.note_store
        target = await store.create(Note(
            id="", title="Old gallery", body="Use the gallery.", keys=("gallery",),
            updated="2010-01-01", source={"claims": {"Use the gallery.": [17]}}))
        peer = await store.create(Note(id="", title="Other", body="Independent.", links=(target.id,)))
        await self.message(f"Retire notes:{target.id}. The project is permanently closed.")
        self.llm.update_memory_projections.return_value = {
            "notes": [{"id": target.id, "body": None, "messages": [1]}]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(self.llm.update_memory_projections.await_count, 1)
        self.assertEqual(self.llm.update_memory_projections.call_args.kwargs["existing_notes"][0]["id"], target.id)
        store = self.make_handler().note_store
        self.assertIsNone(await store.read(target.id))
        self.assertEqual(await store.search(["gallery"]), [])
        self.assertEqual(await store.recall("gallery"), [])
        self.assertEqual((await store.read(peer.id)).links, ())
        saved = json.loads((store.root / ".archive" / f"{target.id}.json").read_text())
        self.assertEqual(saved, {"note": target.to_dict(), "retired_by": [1]})

    async def test_retirement_cannot_use_only_assistant_speculation(self):
        store = self.handler.note_store
        target = await store.create(Note(id="", title="SQLite", body="Keep it.", updated="2000-01-01"))
        await self.storage.add_messages(Message(
            content="Maybe SQLite is no longer needed.", role=RoleType.ASSISTANT, channel="api"))
        self.llm.update_memory_projections.return_value = {
            "notes": [{"id": target.id, "body": None, "messages": [1]}]}
        await self.handler.run_maintenance(force=True)
        self.assertEqual(await store.read(target.id), target)
        self.assertFalse((store.root / ".archive").exists())
        self.assertIn("participant or device evidence", self.handler._last_maintenance["projection_error"])

    async def test_failed_archive_preserves_active_note_and_replays_once(self):
        store = self.handler.note_store
        target = await store.create(Note(id="", title="SQLite", body="Use SQLite."))
        await self.message("The SQLite project is closed.")
        self.llm.update_memory_projections.return_value = {
            "notes": [{"id": target.id, "body": None, "messages": [1]}]}
        with patch("xagent.components.memory.note_memory.atomic_write_bytes", side_effect=OSError("disk")):
            await self.handler.run_maintenance(force=True)
        pending = self.handler.projector._load()
        self.assertIsNotNone(pending["pending"])
        self.assertEqual(await store.read(target.id), target)
        await self.make_handler().projector._apply_pending(pending)
        self.assertIsNone(await store.read(target.id))
        self.assertEqual(self.llm.update_memory_projections.await_count, 1)

    async def test_revised_note_survives_stale_retirement(self):
        store = self.handler.note_store
        note = await store.create(Note(id="", title="SQLite", body="Original."))
        revised = Note(id=note.id, title=note.title, body="Revised.")
        await store.write(revised)
        await store.retire(note, [1])
        self.assertEqual((await store.read(note.id)).body, revised.body)
        self.assertFalse((store.root / ".archive").exists())

    async def test_missing_projection_state_with_existing_memory_does_not_rebuild(self):
        """Copied historical memory without operational cursors must not rebuild."""
        from datetime import timedelta
        historical_day = date.today() - timedelta(days=4)
        await self.memory.append_daily(
            "Existing diary entry that already produced notes",
            target_date=historical_day,
        )
        existing = await self.handler.note_store.create(Note(
            id="", title="Keep me", body="Already projected conclusion.", keys=("keep",)))
        for index in range(5):
            await self.message(content=f"historical {index}")
        projection_path = self.handler.projector.path
        if projection_path.exists():
            projection_path.unlink()
        cursor_path = self.memory.root / ".journal_cursor"
        if cursor_path.exists():
            cursor_path.unlink()
        self.handler = self.make_handler()

        await self.handler.run_maintenance(force=True)

        self.llm.update_memory_projections.assert_not_awaited()
        self.llm.format_diary_entry.assert_not_awaited()
        notes = await self.handler.note_store.list_notes()
        self.assertEqual([note.id for note in notes], [existing.id])
        state = json.loads(projection_path.read_text(encoding="utf-8"))
        self.assertEqual(state["cursor"], 5)
        self.assertEqual(self.handler._read_state_sync(), 5)


    async def test_search_terms_surface_existing_note_without_exact_key_hit(self):
        existing = await self.handler.note_store.create(Note(
            id="", title="API 网关反代方案", body="早期先用 Nginx 顶着。", keys=("nginx",),
        ))
        await self.message("今天把网关反代正式切到 Caddy 了，自动管理证书。")

        async def project(**kwargs):
            editable_ids = [n["id"] for n in kwargs["existing_notes"]]
            self.assertIn(existing.id, editable_ids)
            return {
                "notes": [{
                    "id": existing.id,
                    "title": "API 网关反代方案",
                    "claims": [{"body": "网关反代已切换为 Caddy，由其自动管理 TLS 证书。", "previous": existing.body, "messages": [1]}],
                    "keys": ["Caddy", "网关反代", "TLS", "k4", "k5", "extra_clamped_key"],
                    "links": [],
                }]
            }

        self.llm.update_memory_projections.side_effect = project
        await self.handler.run_maintenance(force=True)
        notes = await self.handler.note_store.list_notes()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].id, existing.id)
        self.assertIn("Caddy", notes[0].body)
        self.assertEqual(len(notes[0].keys), 5)

    async def test_relationship_evidence_allows_agent_context_and_preserves_display_name(self):
        from xagent.schemas import MessageType

        await self.storage.add_messages([
            Message(content="你平时喜欢喝冰美式还是拿铁？", role=RoleType.ASSISTANT, sender_id="agent", channel="api"),
            Message(content="冰美式！", role=RoleType.USER, sender_id="wx_alice", channel="weixin", metadata={"sender_name": "Alice"}),
        ])
        self.llm.update_memory_projections.return_value = {
            "relationships": {
                "weixin:wx_alice": {"body": "Alice 平时偏爱冰美式。", "messages": [1, 2]},
            }
        }
        await self.handler.run_maintenance(force=True)
        card = await self.handler.relationship_store.read_card("weixin:wx_alice")
        self.assertIsNotNone(card)
        self.assertEqual(card.display_name, "Alice")
        self.assertEqual(card.body, "Alice 平时偏爱冰美式。")

        # Later message omits sender_name -> existing display_name "Alice" must be preserved!
        await self.storage.add_messages(
            Message(content="最近在准备马拉松。", role=RoleType.USER, sender_id="wx_alice", channel="weixin", metadata={})
        )
        self.llm.update_memory_projections.return_value = {
            "relationships": {
                "weixin:wx_alice": {"body": "Alice 最近正在准备跑马拉松。", "messages": [3]},
            }
        }
        await self.handler.run_maintenance(force=True)
        updated = await self.handler.relationship_store.read_card("weixin:wx_alice")
        self.assertEqual(updated.display_name, "Alice")
        self.assertIn("马拉松", updated.body)

        # Private reflection can produce a note, and ambient human speaker is extracted while device is ignored.
        await self.storage.add_messages([
            Message(
                content="把 SQLite WAL 和每日快照结合起来最稳妥。",
                role=RoleType.ASSISTANT,
                type=MessageType.CONTEXT_EVENT,
                channel="api",
                metadata={"source": "subconscious", "event_type": "subconscious_thought"},
            ),
            Message(
                content="群里顺便提一句，我下周在东京出差。",
                role=RoleType.ENVIRONMENT,
                type=MessageType.CONTEXT_EVENT,
                channel="weixin",
                room_name="Friends",
                metadata={"speaker_id": "wx_bob", "sender_name": "Bob"},
            ),
            Message(
                content="Desk lamp turned off.",
                role=RoleType.ENVIRONMENT,
                type=MessageType.CONTEXT_EVENT,
                sender_id="device",
                channel="api",
                metadata={"source": "device"},
            ),
        ])

        async def project_reflection_and_ambient(**kwargs):
            types_by_id = {r["id"]: r["type"] for r in kwargs["messages"]}
            self.assertEqual(types_by_id[4], "private_reflection")
            participant_keys = {p["key"] for p in kwargs["participants"]}
            self.assertEqual(participant_keys, {"weixin:wx_bob"})
            return {
                "relationships": {
                    "weixin:wx_bob": {"body": "Bob 下周在东京出差。", "messages": [5]},
                },
                "notes": [{
                    "title": "SQLite 持久化组合策略",
                    "claims": [{"body": "WAL 模式配合每日独立快照备份。", "messages": [4]}],
                    "keys": ["SQLite", "WAL"],
                    "links": [],
                }],
            }

        self.llm.update_memory_projections.side_effect = project_reflection_and_ambient
        await self.handler.run_maintenance(force=True)
        bob_card = await self.handler.relationship_store.read_card("weixin:wx_bob")
        self.assertEqual(bob_card.display_name, "Bob")
        self.assertIn("东京", bob_card.body)
        self.assertEqual(await self.handler.note_store.count(), 1)

    async def test_review_existing_card_even_without_new_claims(self):
        store = self.handler.relationship_store
        await store.write_card(RelationshipCard("api:alice", body="\n\n".join(map(str, range(11)))))
        self.llm.review_relationship.return_value = "Call her Alice."
        await self.message("Hello")
        await self.handler.run_maintenance(force=True)
        self.assertEqual((await store.read_card("api:alice")).body, "Call her Alice.")
        await self.message("Hello again")
        await self.handler.run_maintenance(force=True)
        self.llm.review_relationship.assert_awaited_once()

    async def test_failed_review_preserves_original_and_retries_window(self):
        store = self.handler.relationship_store
        await store.write_card(RelationshipCard("api:alice", body="Original."))
        await self.message("Please call me Alice.")
        self.llm.update_memory_projections.return_value = {"relationships": {
            "api:alice": {"body": "x" * 1100, "messages": [1]}}}
        self.llm.review_relationship.side_effect = ["", '{"claims":[]}', "Call her Alice."]
        await self.handler.run_maintenance(force=True)
        self.assertEqual(self.llm.review_relationship.await_count, 2)
        self.assertEqual((await store.read_card("api:alice")).body, "Original.")
        self.assertEqual(self.handler.projector._load()["cursor"], 0)
        await self.handler.run_maintenance(force=True)
        self.assertEqual(self.handler.projector._load()["cursor"], 1)
        self.assertEqual((await store.read_card("api:alice")).body, "Call her Alice.")

    async def test_review_limits_and_invalid_soft_review_preserve_valid_input(self):
        from xagent.core.relationship_review import needs_review, review_relationship

        self.assertFalse(needs_review("a" * 600))
        body = "b" * 1000
        self.assertTrue(needs_review(body))
        self.llm.review_relationship.return_value = ""
        with self.assertLogs("xagent.core.relationship_review", level="WARNING"):
            self.assertEqual(await review_relationship(self.llm, body), body)
        self.assertEqual(self.llm.review_relationship.await_count, 2)

    async def test_review_does_not_overwrite_concurrent_change(self):
        store = self.handler.relationship_store
        await store.write_card(RelationshipCard("api:alice", body="a" * 601))
        await self.message("Hello")

        async def concurrent_change(body, correction):
            await store.write_card(RelationshipCard("api:alice", body="Hand-edited"))
            return "Short"

        self.llm.review_relationship.side_effect = concurrent_change
        await self.handler.run_maintenance(force=True)
        self.assertEqual((await store.read_card("api:alice")).body, "Hand-edited")
        self.assertEqual(self.handler.projector._load()["cursor"], 0)


class ProjectionModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_reads_only_one_portrait_and_returns_prose(self):
        service = JournalLLMService(client=object())
        service._call_text = AsyncMock(return_value=" Keep it short. ")
        self.assertEqual(await service.review_relationship("Old prose."), "Keep it short.")
        self.assertEqual(service._call_text.await_args.kwargs["user_prompt"], "Old prose.")
        schema = service._build_projection_response_format()["json_schema"]["schema"]["properties"]
        self.assertEqual(set(schema["relationships"]["additionalProperties"]["properties"]), {"body", "messages"})

    async def test_invalid_json_and_types_are_errors_not_no_change(self):
        service = JournalLLMService(client=object())
        sample_messages = [{"id": 1, "role": "user", "content": "A real experience."}]
        for output in ("not json", "[]", '{"notes": {}}', '{"relationships": []}', '{"unexpected": 1}'):
            with self.subTest(output=output):
                service._call_text = AsyncMock(return_value=output)
                with self.assertRaises((ValueError, TypeError)):
                    await service.update_memory_projections(
                        messages=sample_messages,
                        participants=[], existing_cards={}, existing_notes=[], related_notes=[],
                    )

    async def test_empty_messages_never_call_model_and_empty_result_is_valid(self):
        service = JournalLLMService(client=object())
        service._call_text = AsyncMock(return_value="{}")
        await service.update_memory_projections(
            messages=[], participants=[], existing_cards={}, existing_notes=[], related_notes=[],
        )
        service._call_text.assert_not_awaited()
        result = await service.update_memory_projections(
            messages=[{"id": 1, "role": "user", "content": "I greeted Alice."}],
            participants=[], existing_cards={}, existing_notes=[], related_notes=[],
        )
        self.assertEqual(result, {"relationships": {}, "notes": []})
