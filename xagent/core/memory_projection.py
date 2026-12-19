"""Update private portraits and notebook claims from committed experience records.

Operational state holds the cursor, crash-safe staged writes and deferred repairs. The caller holds the maintenance lock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path

from xagent.components.memory import Note, NoteStore, RelationshipCard, RelationshipStore
from xagent.components.memory.markdown_files import claim_paragraphs, paragraph_citations, read_source
from xagent.components.memory.note_memory import MAX_BODY_CHARS, MIN_KEY_CHARS
from xagent.utils.file_lock import finish_write
from xagent.core.journal import ProjectionRejected
from xagent.core.experience import is_memory_worthy, participant
from xagent.core.config import AgentConfig
from xagent.core.inbox import is_scheduled_work
from xagent.core.relationship_review import is_portrait, needs_review, review_relationship
from xagent.core.journal_commits import atomic_write_bytes, read_bytes
from xagent.core.projection_recovery import defer, draft_text, fingerprint, include_valid, salvage, validate_queue

logger = logging.getLogger(__name__)

_WIKI = re.compile(r"\[\[\s*(\d{12})\s*\]\]")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,31}")
_ASCII_STOP_WORDS = frozenset({
    "about", "after", "all", "also", "and", "any", "are", "because", "been",
    "before", "being", "between", "both", "but", "can", "choose", "chosen",
    "could", "did", "does", "doing", "done", "each", "even", "for", "from",
    "get", "got", "had", "has", "have", "having", "her", "here", "him", "his",
    "how", "into", "its", "just", "let", "like", "make", "made", "many", "may",
    "more", "most", "much", "must", "need", "needs", "new", "not", "now", "off",
    "one", "only", "other", "our", "out", "over", "same", "see", "she", "should",
    "some", "still", "such", "take", "than", "that", "the", "their", "them",
    "then", "there", "these", "they", "this", "those", "through", "too", "under",
    "use", "used", "uses", "using", "very", "want", "was", "way", "well", "were",
    "what", "when", "where", "which", "while", "who", "why", "will", "with",
    "without", "would", "you", "your",
})
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_STOP_SPLIT_RE = re.compile(r"[的了是在有我和你他她它这那不也就都而及与或把被让给到去来从向对为着过吗呢吧啊哦嗯哈]+")
_CONTEXT_CHARS = 6000
_MAX_SEARCH_TERMS = 24
_SEARCH_NOTE_LIMIT = 8
_RECENT_RELATED_LIMIT = 8


def _extract_search_terms(text: str) -> list[str]:
    """Extract lightweight ASCII and CJK topic terms for notebook retrieval."""
    seen: set[str] = set()
    terms: list[str] = []

    def add(token: str) -> None:
        folded = token.strip().casefold()
        if len(folded) < MIN_KEY_CHARS or folded in seen:
            return
        seen.add(folded)
        terms.append(token.strip())

    for match in _ASCII_TOKEN_RE.finditer(text or ""):
        token = match.group(0)
        folded = token.casefold()
        if token.isdigit() or folded in _ASCII_STOP_WORDS:
            continue
        if len(token) >= 3 or token.isupper():
            add(token)
        if len(terms) >= _MAX_SEARCH_TERMS:
            return terms

    for run_match in _CJK_RUN_RE.finditer(text or ""):
        for chunk in _CJK_STOP_SPLIT_RE.split(run_match.group(0)):
            if len(chunk) < 2:
                continue
            if len(chunk) <= 6:
                add(chunk)
            else:
                for idx in range(0, len(chunk) - 1, 2):
                    add(chunk[idx : idx + 2])
            if len(terms) >= _MAX_SEARCH_TERMS:
                return terms
    return terms


def _fallback_keys_from_title(title: str) -> list[str]:
    extracted = _extract_search_terms(title)
    if extracted:
        return extracted[:3]
    cleaned = " ".join(str(title or "").split()).strip()
    return [cleaned[:24]] if len(cleaned) >= MIN_KEY_CHARS else []


def _claims_for_prompt(item: Note) -> list[dict]:
    citations = paragraph_citations(item.body, item.source)
    return [{"body": text, "messages": citations.get(text, [])} for text in claim_paragraphs(item.body)]


def _note_for_prompt(note: Note) -> dict:
    return {
        "id": note.id, "title": note.title, "keys": list(note.keys), "links": list(note.links),
        "claims": _claims_for_prompt(note),
    }


def _validate_refs(refs: object, current_ids: set[int], prior_ids=(), person_ids=None) -> list[int]:
    if not isinstance(refs, list) or not refs or any(type(i) is not int for i in refs):
        raise ValueError("Each judgment needs a non-empty list of integer message IDs.")
    cited = set(refs)
    if cited - current_ids - set(prior_ids) or cited.isdisjoint(current_ids):
        raise ValueError("Cite current records and only relevant prior evidence of this same judgment.")
    if person_ids is not None and cited.isdisjoint(person_ids):
        raise ValueError("Each portrait update must cite a current record from that person.")
    return sorted(cited)


def _apply_note_claim_edits(
    existing: Note | None, edits: object, current_ids: set[int], *, link_targets: set[str],
) -> tuple[str, dict]:
    """Apply one atomic batch against the original paragraphs and their citations."""
    if not isinstance(edits, list) or not edits:
        raise ValueError("Supply a non-empty claims array.")
    original = claim_paragraphs(existing.body) if existing else []
    source = existing.source if existing else {}
    prior_citations = paragraph_citations(existing.body, source) if existing else {}
    citations = dict(prior_citations)
    replacements = {}
    additions = []
    for edit in edits:
        if not isinstance(edit, dict) or not {"body", "messages"} <= edit.keys() <= {"body", "messages", "previous"}:
            raise ValueError("Each claim edit requires body and messages, with an optional previous paragraph.")
        previous = edit.get("previous")
        if "previous" in edit and (not isinstance(previous, str) or original.count(previous) != 1):
            raise ValueError("previous must match exactly one existing paragraph.")
        body = edit["body"]
        if body is None and previous is None:
            raise ValueError("Removing a claim requires its previous paragraph.")
        if body is not None:
            if not isinstance(body, str) or not body.strip() or len(body.strip().splitlines()) != 1:
                raise ValueError("Each judgment must be one non-empty line.")
            body = body.strip()
            body = _WIKI.sub(lambda m: m.group(0) if m[1] in link_targets else m[1], body)
            if previous is None and body in original:
                previous = body  # Reconfirming a known paragraph without rewriting the document.
            if body != previous and (body in original or body in citations):
                raise ValueError("Duplicate judgment text.")
        if previous in replacements:
            raise ValueError("An existing paragraph may be edited only once per batch.")
        refs = _validate_refs(edit["messages"], current_ids, prior_citations.get(previous, ()))
        if previous is None:
            additions.append(body)
        else:
            replacements[previous] = body
            citations.pop(previous, None)
        if body is not None:
            citations[body] = prior_citations.get(body, refs) if body == previous else refs

    kept = [replacements.get(paragraph, paragraph) for paragraph in original]
    body = "\n\n".join(p for p in kept + additions if p)
    if len(body) > MAX_BODY_CHARS:
        raise ValueError(f"Body exceeds {MAX_BODY_CHARS} chars. Condense or propose a distinct topic.")
    provenance = {"claims": citations}
    if any(paragraph not in citations for paragraph in claim_paragraphs(body)):
        legacy_key = "legacy_messages" if "claims" in source else "messages"
        provenance.update(legacy_messages=source.get(legacy_key, []), diary=source.get("diary", []))
    return body, read_source(provenance, body)


class MemoryProjector:
    def __init__(
        self,
        root: Path,
        notes: NoteStore,
        relationships: RelationshipStore,
        llm,
        source_chars: int = 24000,
    ):
        self.root = root
        self.path = root / ".memory_projection.json"
        self.notes = notes
        self.relationships = relationships
        self.llm = llm
        self.source_chars = source_chars

    def _load(self) -> dict:
        raw = read_bytes(self.path)
        if not raw:
            return {"cursor": None, "pending": None}
        state = json.loads(raw)
        if not isinstance(state, dict) or set(state) - {"cursor", "pending", "deferred"}:
            raise ValueError("Invalid memory projection state")
        cursor = state.get("cursor")
        if cursor is not None and (type(cursor) is not int or cursor < 0):
            raise ValueError("Invalid memory projection cursor")
        staged = state.get("pending") or {}
        validate_queue(state.get("deferred", []), staged.get("cursor", cursor) or 0)
        state.setdefault("pending", None)
        state.setdefault("cursor", None)
        return state

    async def _save(self, state: dict) -> None:
        content = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        await finish_write(asyncio.to_thread(atomic_write_bytes, self.path, content))

    def projection_files_exist(self) -> bool:
        """True when notes or relationship cards already exist on disk."""
        for dirname in (AgentConfig.NOTES_DIRNAME, AgentConfig.RELATIONSHIPS_DIRNAME):
            directory = self.root / dirname
            if directory.exists() and any(
                path.is_file() and path.stat().st_size > 0
                for path in directory.rglob("*.md")
            ):
                return True
        return False

    async def ensure_initialized(self, processed: int, *, adopt_existing: bool = False) -> None:
        """Initialize a missing projection cursor without rebuilding copied memory."""
        state = await asyncio.to_thread(self._load)
        if type(state["cursor"]) is int:
            return
        if adopt_existing or self.projection_files_exist():
            logger.warning(
                "Projection cursor missing while established memory exists; "
                "seeding cursor to %d without rebuilding projections",
                processed,
            )
            cursor = processed
        else:
            cursor = 0
        await self._save({"cursor": cursor, "pending": None})

    async def _context(self, text: str, people: list[dict], existing_cards: dict):
        cards: dict[str, str] = {}
        kept_people: list[dict] = []
        used = 0
        for person in people:
            card = existing_cards.get(person["key"])
            record = card.body if card else None
            size = len(json.dumps(record, ensure_ascii=False)) if record else 0
            if used + size > _CONTEXT_CHARS:
                continue
            kept_people.append(person)
            if record:
                cards[card.key] = record
            used += size

        # Dual-path note retrieval: exact trigger keys + topic term search over title/body.
        notebook = await self.notes.snapshot()
        recalled = notebook.recall(text, limit=None)
        terms = _extract_search_terms(text)
        searched = notebook.search(terms, limit=_SEARCH_NOTE_LIMIT) if terms else []
        seen_candidates: set[str] = set()
        candidate_notes: list[Note] = []
        # Explicit references must work even without a trigger key in the message.
        folded = text.casefold()
        named = [n for n in notebook.notes if f"notes:{n.id}" in text
                 or (len(n.title) >= MIN_KEY_CHARS and n.title.casefold() in folded)]
        for note in [*named, *recalled, *searched]:
            if note.id not in seen_candidates:
                seen_candidates.add(note.id)
                candidate_notes.append(note)

        existing: list[dict] = []
        related: list[dict] = []
        allowed: set[str] = set()
        for note in candidate_notes:
            record = _note_for_prompt(note)
            size = len(json.dumps(record, ensure_ascii=False))
            if used + size > _CONTEXT_CHARS:
                continue
            existing.append(record)
            allowed.add(note.id)
            used += size

        summary_candidates: list[Note] = []
        for record in existing:
            note = notebook.read(record["id"])
            if note is not None:
                summary_candidates.extend(notebook.neighbours(note, limit=3))
        summary_candidates.extend(notebook.search([], limit=_RECENT_RELATED_LIMIT))

        for item in summary_candidates:
            if item.id in allowed:
                continue
            summary = {
                "id": item.id,
                "title": item.title,
                "snippet": item.snippet[: AgentConfig.NOTEBOOK_SNIPPET_MAX_CHARS],
            }
            size = len(json.dumps(summary, ensure_ascii=False))
            if used + size <= _CONTEXT_CHARS:
                related.append(summary)
                allowed.add(item.id)
                used += size

        return kept_people, cards, existing, related, allowed

    async def project_messages(self, processed: int, storage, batch_size: int, status: dict) -> bool:
        state = await asyncio.to_thread(self._load)
        if state["cursor"] is None:
            await self.ensure_initialized(processed)
            state = await asyncio.to_thread(self._load)
        if state["pending"] is not None:
            await finish_write(self._apply_pending(state))
        start = state["cursor"]
        end = min(processed, start + batch_size)
        retry = None
        if start >= end:
            # Fresh work always wins. A later projection may contain a correction.
            retry = next((r for r in state.get("deferred", [])
                          if r["end"] == start and r["retry_at"] is not None
                          and r["retry_at"] <= time.time()), None)
            if retry is None:
                return False
            start, end = retry["start"], retry["end"]

        messages = await storage.get_messages_in_cursor_range(start, end)
        records: list[dict] = []
        people: dict[str, dict] = {}
        size = 0
        for message in messages:
            if not is_memory_worthy(message):
                continue
            record_id = message.metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY]
            metadata = message.metadata or {}
            source = metadata.get("source")
            record_type = message.type.value
            if is_scheduled_work(metadata):
                record_type = "scheduled_task"
            elif message.role.value == "assistant" and source == "subconscious":
                record_type = "private_reflection"
            record = {
                "id": record_id,
                "role": message.role.value,
                "type": record_type,
                "source": source,
                "channel": message.channel,
                "room": message.room_name,
                "timestamp": message.timestamp,
                "content": message.content,
            }
            if message.recipient_id:
                record["recipient"] = message.recipient_id
            speaker = participant(message)
            if speaker:
                key = self.relationships.primary_key(speaker["key"])
                record["person"] = key
                record["sender"] = speaker["key"]
                channel, user_id = self.relationships.split_key(key)
                speaker = dict(speaker, key=key, channel=channel, user_id=user_id)
            cost = len(json.dumps(record, ensure_ascii=False))
            if records and size + cost > self.source_chars:
                end = record_id - 1
                break
            if speaker:
                existing_person = people.get(key)
                if existing_person and not speaker.get("display_name"):
                    speaker["display_name"] = existing_person.get("display_name", "")
                people[key] = speaker
            records.append(record)
            size += cost

        if retry and fingerprint(records) != retry["fingerprint"]:
            retry.update(reason="Source records changed. Review required.", retry_at=None)
            await self._save(state)
            return False
        if not records:
            state["cursor"] = end
            await self._save(state)
            return end < processed

        text = "\n".join(r["content"] for r in records)
        day = datetime.fromtimestamp(records[-1]["timestamp"]).date().isoformat()
        issues = [retry["reason"]] if retry else []
        draft = retry["draft"] if retry else ""
        accepted = {"relationships": {}, "notes": []}
        for attempt in range(1 if retry else 0, 2):
            existing = {c.key: c for c in await self.relationships.read_cards(list(people))}
            persons, cards, notes, related, allowed = await self._context(text, list(people.values()), existing)
            editable = {n["id"]: n for n in notes}
            inputs = dict(
                messages=records,
                participants=persons,
                existing_cards=cards,
                existing_notes=notes,
                related_notes=related,
            )
            if issues:
                inputs.update(correction="; ".join(issues)[:1200], rejected_draft=draft)
            rejected = None
            try:
                changes = await self.llm.update_memory_projections(**inputs)
            except ProjectionRejected as exc:
                rejected = str(exc)
                changes = salvage(exc.draft)
                if exc.draft:
                    draft = draft_text(exc.draft)
            except Exception as exc:
                if not attempt:
                    raise  # No draft yet. Leave the source cursor untouched.
                rejected = f"Correction unavailable ({type(exc).__name__})."
                changes = {}
            if attempt and isinstance(changes, dict):
                if not any(changes.values()) or changes == accepted:
                    rejected = rejected or "Correction omitted the rejected update."
                changes = include_valid(changes, accepted)
            pending, issues = await self._prepare(
                changes, persons, cards, editable, allowed, day, end, records,
                accepted=accepted if not attempt else None,
            )
            if retry and not pending["relationships"] and not pending["notes"]:
                rejected = rejected or "No verified repair produced. Review required."
            if rejected:
                issues.insert(0, rejected)
            if not issues:
                break
            if not rejected:
                draft = draft_text(changes)

        if issues:
            summary = "; ".join(issues)
            defer(state, start, end, records, summary, draft, retry)
            status["projection_error"] = summary
            logger.warning("Deferred projection repair for cursors (%d, %d], issues=%d", start, end, len(issues))
        elif retry:
            state["deferred"].remove(retry)
            if not state["deferred"]:
                del state["deferred"]

        await self._review_relationships(pending, existing, day)
        state["pending"] = pending
        await self._save(state)
        await finish_write(self._apply_pending(state))
        return end < processed

    async def _review_relationships(self, pending: dict, existing: dict, day: str) -> None:
        """Review final drafts once, including large cards omitted from the shared prompt."""
        writes = pending["relationships"]
        changed = {record["key"] for record in writes}
        for key, card in existing.items():
            if key not in changed and needs_review(card.body):
                writes.append({"key": key, "body": card.body, "display_name": card.display_name, "updated": day})
        for record in list(writes):
            if not record["body"] or not needs_review(record["body"]):
                continue
            key = record["key"]
            body = await review_relationship(self.llm, record["body"])
            previous = existing.get(key)
            if await self.relationships.read_card(key) != previous:
                raise ValueError("Relationship changed during compaction. Retry with the current card.")
            if previous and previous.body == body:
                writes.remove(record)
            else:
                record["body"] = body

    async def _prepare(
        self,
        changes: object,
        people: list[dict],
        supplied_cards: dict,
        editable: dict[str, dict],
        allowed: set[str],
        journal_date: str,
        through: int,
        records: list[dict],
        *, accepted: dict | None = None,
    ) -> tuple[dict, list[str]]:
        writes = {"cursor": through, "relationships": [], "notes": []}
        issues: list[str] = []
        if not isinstance(changes, dict) or set(changes) - {"relationships", "notes"}:
            return writes, ["Expected top-level object with only `relationships` and `notes`."]
        cards = changes.get("relationships", {})
        proposals = changes.get("notes", [])
        if not isinstance(cards, dict) or not isinstance(proposals, list):
            return writes, ["`relationships` must be an object and `notes` must be an array."]

        proposals = list(proposals)
        people_by_key = {person["key"]: person for person in people}
        all_record_ids = {r["id"] for r in records}

        for key, change in cards.items():
            if key not in people_by_key:
                issues.append(f"Unknown relationship key `{key}` (allowed: {sorted(people_by_key)}).")
                continue
            if not isinstance(change, dict) or set(change) != {"body", "messages"}:
                issues.append(f"Relationship {key} requires a complete body and current messages.")
                continue
            existing_card = await self.relationships.read_card(key)
            if (existing_card.body if existing_card else None) != supplied_cards.get(key):
                issues.append(f"Relationship {key} changed during review. Reconsider the current portrait.")
                continue
            try:
                # Check attribution before discarding these transient input references.
                _validate_refs(change["messages"], all_record_ids,
                               person_ids={r["id"] for r in records if r.get("person") == key})
            except ValueError as exc:
                issues.append(f"Relationship {key}: {exc}")
                continue
            body = change["body"]
            if body is None:
                if existing_card:
                    writes["relationships"].append({"key": key, "body": None})
                continue
            if not is_portrait(body):
                issues.append(f"Relationship {key} requires plain nonempty prose without metadata.")
                continue
            body = body.strip()
            if existing_card and body == existing_card.body:
                continue
            name = people_by_key[key].get("display_name") or (existing_card.display_name if existing_card else "")
            writes["relationships"].append({"key": key, "body": body, "display_name": name, "updated": journal_date})

        if accepted is not None:
            accepted["relationships"].update({item["key"]: cards[item["key"]] for item in writes["relationships"]})
        all_notes = {note.id: note for note in await self.notes.list_notes()}
        reserved = set(all_notes)
        seen: set[str] = set()
        deleted = set()
        # An assistant's speculation or a scheduled reminder cannot retire a note on its own.
        external_ids = {r["id"] for r in records if r.get("person") or
                        (r["type"] == "context_event" and r.get("source") == "device")}
        validated_removals = {}
        for index, proposal in enumerate(proposals):
            if not isinstance(proposal, dict) or set(proposal) != {"id", "body", "messages"} or proposal["body"] is not None:
                continue
            note_id = proposal["id"]
            if isinstance(note_id, str) and note_id in editable:
                try:
                    refs = _validate_refs(proposal["messages"], all_record_ids)
                except ValueError:
                    continue
                current = all_notes.get(note_id)
                if not current or _note_for_prompt(current) != editable[note_id] or external_ids.isdisjoint(refs):
                    continue
                deleted.add(note_id)
                validated_removals[index] = refs

        for index, proposal in enumerate(proposals):
            if not isinstance(proposal, dict):
                issues.append("Each note must be an object.")
                continue
            note_id = proposal.get("id")
            if note_id is not None and (not isinstance(note_id, str) or note_id not in editable or note_id in seen):
                issues.append(
                    f"Unknown, non-editable, or repeated note id `{note_id}` (editable: {sorted(editable)})."
                )
                continue
            existing_note = all_notes.get(note_id) if note_id else None
            if proposal.get("body", "") is None:
                if index not in validated_removals:
                    issues.append("Retirement requires an unchanged editable note and current participant or device evidence.")
                    continue
                seen.add(note_id)
                if accepted is not None:
                    accepted["notes"].append(proposal)
                writes["notes"].append({"id": note_id, "body": None, "messages": validated_removals[index],
                                        "original": existing_note.to_dict()})
                continue
            if set(proposal) - {"id", "title", "claims", "keys", "links"}:
                issues.append("Note changes require title and claim edits, with optional id, keys and links.")
                continue
            targets = (allowed | (set(existing_note.links) if existing_note else set())) - deleted - {note_id}
            try:
                body, source = _apply_note_claim_edits(
                    existing_note, proposal.get("claims"), all_record_ids, link_targets=targets,
                )
            except ValueError as exc:
                issues.append(f"Note: {exc}")
                continue
            title = proposal.get("title")
            raw_keys = proposal.get("keys", list(existing_note.keys) if existing_note else [])
            links = proposal.get("links", list(existing_note.links) if existing_note else [])
            if not isinstance(title, str) or not title.strip():
                issues.append("Note `title` must be non-empty text.")
                continue
            if not body:
                issues.append("To retire an entire note, supply id, null body and current evidence.")
                continue
            if not isinstance(raw_keys, list) or not all(isinstance(k, str) for k in raw_keys):
                issues.append("Note `keys` must be an array of strings.")
                continue
            if not isinstance(links, list) or not all(isinstance(link, str) for link in links):
                issues.append("Note `links` must be an array of note ID strings.")
                continue
            cleaned_keys = [k.strip() for k in raw_keys if len(k.strip()) >= MIN_KEY_CHARS]
            if not cleaned_keys:
                cleaned_keys = _fallback_keys_from_title(title)
            if not cleaned_keys:
                issues.append(f"Note `{title}` needs at least one trigger key of >= {MIN_KEY_CHARS} chars.")
                continue

            if note_id:
                seen.add(note_id)
            else:
                note_id = self.notes.next_id(reserved=reserved)
                reserved.add(note_id)

            candidate = NoteStore.normalize(Note(
                id=note_id,
                title=title,
                body=body,
                keys=tuple(cleaned_keys),
                links=tuple(link for link in [*links, *_WIKI.findall(body)] if link in targets),
                source=source,
                updated=journal_date,
            ))

            def content(note: Note):
                return (
                    note.title,
                    note.body,
                    frozenset(key.casefold() for key in note.keys),
                    frozenset(note.links),
                )

            if existing_note and content(existing_note) == content(candidate) and existing_note.source == source:
                continue

            # Similar wording or shared keywords alone never authorize a merge.
            peers = [n for n in all_notes.values() if n.id != note_id and n.id not in deleted]
            key = candidate.title.casefold()
            if not existing_note and any(
                n.body == candidate.body and (n.title.casefold() == key or n.source == candidate.source)
                for n in peers
            ):
                continue
            base = re.sub(r"(?:\s*[(（]\d+[)）])+$", "", key).rstrip()
            if any(n.title.casefold() == base for n in peers) and base != key:
                issues.append("Numbered continuations are not notes. Revise the original decision or name a distinct one.")
                continue
            if (not existing_note or existing_note.title.casefold() != key) and any(
                n.title.casefold() == key for n in peers
            ):
                issues.append("Note title already exists. Revise the editable decision by id or use a distinct title.")
                continue
            if accepted is not None:
                accepted["notes"].append(proposal)
            writes["notes"].append(candidate.to_dict())
            all_notes[note_id] = candidate

        return writes, issues

    async def _apply_pending(self, state: dict) -> None:
        pending = state["pending"]
        for record in pending["relationships"]:
            if "claims" not in record and record["body"] is None:
                await self.relationships.delete_card(record["key"])
            else:
                await self.relationships.write_card(RelationshipCard.from_record(record))
        for record in pending["notes"]:
            if record["body"] is None and "original" in record:
                await self.notes.retire(NoteStore.normalize(Note(**record["original"])), record["messages"])
            elif record["body"] is None:
                await self.notes.delete(record["id"])  # Legacy pending deletion.
            else:
                await self.notes.write(Note(**record))
        state["cursor"] = pending["cursor"]
        state["pending"] = None
        await self._save(state)
