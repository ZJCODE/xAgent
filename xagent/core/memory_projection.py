"""Single-track incremental memory projections from committed experience records.

Operational state in ``.memory_projection.json`` holds only ``cursor`` (int) and
``pending`` (crash-safe staged writes). The caller holds the maintenance lock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from xagent.components.memory import Note, NoteStore, RelationshipCard, RelationshipClaim, RelationshipStore
from xagent.components.memory.markdown_files import claim_paragraphs, read_source
from xagent.components.memory.note_memory import MAX_BODY_CHARS, MIN_KEY_CHARS
from xagent.utils.file_lock import finish_write
from xagent.core.experience import is_memory_worthy, participant
from xagent.core.config import AgentConfig
from xagent.core.inbox import is_scheduled_work
from xagent.core.journal_commits import atomic_write_bytes, read_bytes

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
    citations = item.source.get("claims", {})
    return [{"body": text, "messages": citations.get(text, [])} for text in claim_paragraphs(item.body)]


def _validate_refs(refs: object, current_ids: set[int], prior_ids=(), person_ids=None) -> list[int]:
    if not isinstance(refs, list) or not refs or any(type(i) is not int for i in refs):
        raise ValueError("Each judgment needs a non-empty list of integer message IDs.")
    cited = set(refs)
    if cited - current_ids - set(prior_ids) or cited.isdisjoint(current_ids):
        raise ValueError("Cite current records and only relevant prior evidence of this same judgment.")
    if person_ids is not None and cited.isdisjoint(person_ids):
        raise ValueError("Each relationship judgment must cite a current record from that person.")
    return sorted(cited)


def _apply_note_claim_edits(
    existing: Note | None, edits: object, current_ids: set[int], *, link_targets: set[str],
) -> tuple[str, dict]:
    """Apply one atomic batch against the original paragraphs and their citations."""
    if not isinstance(edits, list) or not edits:
        raise ValueError("Supply a non-empty claims array.")
    original = claim_paragraphs(existing.body) if existing else []
    source = existing.source if existing else {}
    prior_citations = source.get("claims", {})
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
            citations[body] = prior_citations.get(body, refs) if "previous" not in edit else refs

    kept = [replacements.get(paragraph, paragraph) for paragraph in original]
    body = "\n\n".join([p for p in kept if p is not None] + additions)
    if len(body) > MAX_BODY_CHARS:
        raise ValueError(f"Body exceeds {MAX_BODY_CHARS} chars; condense the changed judgment.")
    provenance = {"claims": citations}
    if any(paragraph not in citations for paragraph in claim_paragraphs(body)):
        legacy_key = "legacy_messages" if "claims" in source else "messages"
        provenance.update(legacy_messages=source.get(legacy_key, []), diary=source.get("diary", []))
    return body, read_source(provenance, body)


def _edit_relationship_claims(
    existing: RelationshipCard | None, edits: object, current_ids: set[int], person_ids: set[int],
) -> list[RelationshipClaim]:
    """Apply one atomic batch against the original ordered claims."""
    if not isinstance(edits, list) or not edits:
        raise ValueError("Supply a non-empty claims array.")
    original = {claim.id: claim for claim in existing.claims} if existing else {}
    result = original.copy()
    original_counts = Counter(claim.body for claim in original.values())
    edited = set()
    for edit in edits:
        if not isinstance(edit, dict) or not {"body", "messages"} <= edit.keys() <= {"body", "messages", "id"}:
            raise ValueError("Relationship claim edits require body, messages and optionally an existing id.")
        claim_id = edit.get("id")
        prior = None
        if "id" in edit:
            if not isinstance(claim_id, str) or claim_id not in original:
                raise ValueError("Use a claim id supplied for this person.")
            if claim_id in edited:
                raise ValueError("Update each claim id only once per batch.")
            prior = original[claim_id]
            edited.add(claim_id)
        refs = _validate_refs(edit["messages"], current_ids, prior.messages if prior else (), person_ids)
        body = edit["body"]
        if body is None:
            if prior is None:
                raise ValueError("Removing a relationship claim requires its id.")
            del result[claim_id]
            continue
        if not isinstance(body, str) or not body.strip() or len(body.strip().splitlines()) != 1:
            raise ValueError("Each judgment must be one non-empty line.")
        body = body.strip()
        if prior is None and body in original_counts:
            # A new, independently cited observation can repair a unique legacy claim.
            # Never replace an existing citation or guess between duplicate paragraphs.
            if original_counts[body] == 1:
                old = next(c for c in original.values() if c.body == body)
                if not old.messages and old.id not in edited and set(refs) <= person_ids:
                    result[old.id] = RelationshipClaim(old.id, body, tuple(refs))
                    edited.add(old.id)
            continue
        claim_id = prior.id if prior else uuid4().hex
        result[claim_id] = RelationshipClaim(claim_id, body, tuple(refs))
    claims = list(result.values())
    bodies = [claim.body for claim in claims]
    # Legacy prose can contain repeated paragraphs; reject only newly introduced duplicates.
    if any(n > max(1, original_counts[text]) for text, n in Counter(bodies).items()):
        raise ValueError("Duplicate relationship judgment text.")
    if len("\n\n".join(bodies)) > MAX_BODY_CHARS:
        raise ValueError(f"Body exceeds {MAX_BODY_CHARS} chars; condense the changed judgment.")
    return claims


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
        if not isinstance(state, dict) or set(state) - {"cursor", "pending"}:
            raise ValueError("Invalid memory projection state")
        cursor = state.get("cursor")
        if cursor is not None and (type(cursor) is not int or cursor < 0):
            raise ValueError("Invalid memory projection cursor")
        return {"cursor": cursor, "pending": state.get("pending")}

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

    async def _context(self, text: str, people: list[dict]):
        cards: dict[str, dict] = {}
        kept_people: list[dict] = []
        used = 0
        existing_cards = {
            card.key: card
            for card in await self.relationships.read_cards([person["key"] for person in people])
        }
        for person in people:
            card = existing_cards.get(person["key"])
            record = {"claims": [c.to_dict() for c in card.claims]} if card else None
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
        for note in [*recalled, *searched]:
            if note.id not in seen_candidates:
                seen_candidates.add(note.id)
                candidate_notes.append(note)

        existing: list[dict] = []
        related: list[dict] = []
        allowed: set[str] = set()
        for note in candidate_notes:
            record = {
                "id": note.id, "title": note.title, "keys": list(note.keys), "links": list(note.links),
                "claims": _claims_for_prompt(note),
            }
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
        if start >= end:
            return False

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

        if not records:
            state["cursor"] = end
            await self._save(state)
            return end < processed

        text = "\n".join(r["content"] for r in records)
        day = datetime.fromtimestamp(records[-1]["timestamp"]).date().isoformat()
        pending = {"cursor": end, "relationships": [], "notes": []}
        issues: list[str] = []
        for attempt in range(2):
            persons, cards, notes, related, allowed = await self._context(text, list(people.values()))
            editable = {n["id"] for n in notes}
            inputs = dict(
                messages=records,
                participants=persons,
                existing_cards=cards,
                existing_notes=notes,
                related_notes=related,
            )
            if issues:
                inputs["correction"] = "; ".join(issues)
            changes = await self.llm.update_memory_projections(**inputs)
            pending, issues = await self._prepare(
                changes, persons, cards, editable, allowed, day, end, records,
            )
            if not issues:
                break
            if attempt == 1:
                summary = "; ".join(issues)
                logger.warning("Dropped invalid projection items after retry: %s", summary)
                status["projection_error"] = summary

        state["pending"] = pending
        await self._save(state)
        await finish_write(self._apply_pending(state))
        return end < processed

    async def _prepare(
        self,
        changes: object,
        people: list[dict],
        supplied_cards: dict,
        editable: set[str],
        allowed: set[str],
        journal_date: str,
        through: int,
        records: list[dict],
    ) -> tuple[dict, list[str]]:
        writes = {"cursor": through, "relationships": [], "notes": []}
        issues: list[str] = []
        if not isinstance(changes, dict) or set(changes) - {"relationships", "notes"}:
            return writes, ["Expected top-level object with only `relationships` and `notes`."]
        cards = changes.get("relationships", {})
        proposals = changes.get("notes", [])
        if not isinstance(cards, dict) or not isinstance(proposals, list):
            return writes, ["`relationships` must be an object and `notes` must be an array."]

        people_by_key = {person["key"]: person for person in people}
        all_record_ids = {r["id"] for r in records}

        for key, change in cards.items():
            if key not in people_by_key:
                issues.append(f"Unknown relationship key `{key}` (allowed: {sorted(people_by_key)}).")
                continue
            if not isinstance(change, dict) or set(change) != {"claims"}:
                issues.append(f"Relationship {key} requires a claims array.")
                continue
            existing_card = await self.relationships.read_card(key)
            current_claims = [c.to_dict() for c in existing_card.claims] if existing_card else []
            if current_claims != supplied_cards.get(key, {}).get("claims", []):
                issues.append(f"Relationship {key} changed during review. Reconsider the current claims.")
                continue
            try:
                claims = _edit_relationship_claims(
                    existing_card, change["claims"], all_record_ids,
                    person_ids={r["id"] for r in records if r.get("person") == key},
                )
            except ValueError as exc:
                issues.append(f"Relationship {key}: {exc}")
                continue
            if not claims:
                writes["relationships"].append({"key": key, "body": None})
                continue
            if existing_card and existing_card.claims == tuple(claims):
                continue
            person = people_by_key[key]
            display_name = person.get("display_name") or (existing_card.display_name if existing_card else "")
            writes["relationships"].append({
                "key": key,
                "claims": [claim.to_dict() for claim in claims],
                "display_name": display_name,
                "channel": person["channel"],
                "user_id": person["user_id"],
                "updated": journal_date,
                "legacy_source": existing_card.legacy_source if existing_card else {},
            })

        all_notes = {note.id: note for note in await self.notes.list_notes()}
        reserved = set(all_notes)
        seen: set[str] = set()
        deleted = set()
        validated_removals = set()
        for index, proposal in enumerate(proposals):
            if not isinstance(proposal, dict) or set(proposal) != {"id", "body", "messages"} or proposal["body"] is not None:
                continue
            note_id = proposal["id"]
            if isinstance(note_id, str) and note_id in editable:
                try:
                    _validate_refs(proposal["messages"], all_record_ids)
                except ValueError:
                    continue
                deleted.add(note_id)
                validated_removals.add(index)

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
                    issues.append("Deleting a note requires an editable id and current evidence.")
                    continue
                seen.add(note_id)
                writes["notes"].append({"id": note_id, "body": None})
                continue
            if set(proposal) - {"id", "title", "claims", "keys", "links"}:
                issues.append("Note changes require title and claim edits, with optional id, keys and links.")
                continue
            targets = (allowed | (set(existing_note.links) if existing_note else set())) - deleted - {note_id}
            try:
                body, source = _apply_note_claim_edits(existing_note, proposal.get("claims"), all_record_ids, link_targets=targets)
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
                stamp = datetime.strptime(self.notes.next_id(), "%Y%m%d%H%M")
                while stamp.strftime("%Y%m%d%H%M") in reserved:
                    stamp += timedelta(minutes=1)
                note_id = stamp.strftime("%Y%m%d%H%M")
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
            if not existing_note and any(
                (other.title.casefold(), other.body) == (candidate.title.casefold(), candidate.body)
                for other in all_notes.values()
            ):
                continue
            writes["notes"].append(candidate.to_dict())
            all_notes[note_id] = candidate

        return writes, issues

    async def _apply_pending(self, state: dict) -> None:
        pending = state["pending"]
        for record in pending["relationships"]:
            if "claims" not in record and record["body"] is None:
                await self.relationships.delete_card(record["key"])
            else:
                await self.relationships.write_card(RelationshipCard(**record))
        for record in pending["notes"]:
            if record["body"] is None:
                await self.notes.delete(record["id"])
            else:
                await self.notes.write(Note(**record))
        state["cursor"] = pending["cursor"]
        state["pending"] = None
        await self._save(state)
