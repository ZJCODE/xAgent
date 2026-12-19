"""Topic-addressed conclusions grounded in original experience records.

One idea per note, immutable ids, and meaningful links keep the notebook
navigable. Personal background and preferences belong on relationship cards.

This class owns file layout and I/O only. Deciding *what* is worth a note and
*when* to write one lives in higher layers (note tools, journal service, memory
handler), mirroring how :class:`MarkdownMemory` separates storage from policy.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from xagent.core.journal_commits import atomic_write_bytes, sync_directory
from xagent.utils.search_terms import normalize_terms, score_text

from .markdown_files import claim_paragraphs, delete_markdown, read_source, split_frontmatter, write_markdown

logger = logging.getLogger(__name__)

MAX_TITLE_CHARS = 80
MAX_BODY_CHARS = 2000
MAX_KEYS = 5
MIN_KEY_CHARS = 2

_ID_PATTERN = re.compile(r"^(\d{12})(?:-|\.md$)")
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_WIKI_LINK_PATTERN = re.compile(r"\[\[\s*(\d{12})\s*\]\]")


@dataclass(frozen=True)
class Note:
    """One atomic notebook entry.

    ``id`` is a 12-digit ``YYYYMMDDHHMM`` stamp that never changes, so titles
    can be rewritten without breaking links. ``body`` is first-person prose in
    the agent's own words. ``keys`` are the trigger surfaces the note declares
    for later recall.
    """

    id: str
    title: str
    body: str
    keys: Tuple[str, ...] = ()
    links: Tuple[str, ...] = ()
    source: Dict[str, Any] = field(default_factory=dict)
    updated: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.body.strip() and not self.title.strip()

    @property
    def match_keys(self) -> Tuple[str, ...]:
        """Trigger surfaces used to recall this note from an incoming message.

        The note declares how it wants to be found, which keeps auto-recall
        free of a tokenizer: instead of splitting the message into terms, the
        message is scanned for these keys.
        """
        return self.keys

    @property
    def snippet(self) -> str:
        """First paragraph line, for index rows that show a taste of the body."""
        for line in self.body.splitlines():
            text = line.strip()
            if text:
                return text
        return ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "body": self.body,
            "keys": list(self.keys),
            "links": list(self.links),
            "source": dict(self.source),
            "updated": self.updated,
        }


@dataclass(frozen=True)
class NoteSnapshot:
    """Resolved cards from one directory scan, ordered newest id first."""

    notes: tuple[Note, ...]

    @cached_property
    def _by_id(self) -> dict[str, Note]:
        return {note.id: note for note in self.notes}

    def read(self, note_id: str) -> Optional[Note]:
        """Read one note by id."""
        normalized = str(note_id or "").strip()
        if not normalized:
            return None
        for note in self.notes:
            if note.id == normalized:
                return note
        return None

    def neighbours(self, note: Note, limit: int = 3) -> List[Note]:
        """Return one hop of links plus backlinks, outbound links first."""
        notes = self._by_id
        ordered: List[Note] = []
        seen = {note.id}
        for link_id in note.links:
            linked = notes.get(link_id)
            if linked is not None and linked.id not in seen:
                seen.add(linked.id)
                ordered.append(linked)
        for candidate in notes.values():
            if candidate.id in seen:
                continue
            if note.id in candidate.links:
                seen.add(candidate.id)
                ordered.append(candidate)
        return ordered[: max(0, int(limit))]

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def recall(self, text: str, limit: Optional[int] = 4) -> List[Note]:
        """Recall notes whose declared keys appear in *text*.

        The match runs in reverse — each note's own trigger keys are searched
        for inside the message — so no tokenizer is needed and Chinese behaves
        the same as English.
        """
        haystack = str(text or "").strip()
        if not haystack:
            return []

        folded = haystack.casefold()
        scored: List[Tuple[int, str, str, Note]] = []
        for note in self.notes:
            keys = note.match_keys
            if not keys:
                continue
            hits = sum(1 for key in keys if key.casefold() in folded)
            if hits <= 0:
                continue
            scored.append((hits, note.updated or note.id, note.id, note))
        scored.sort(key=lambda item: item[:3], reverse=True)
        if limit is not None:
            scored = scored[:max(0, int(limit))]
        return [item[3] for item in scored]

    def search(
        self,
        terms: Sequence[str],
        limit: int = 10,
    ) -> List[Note]:
        """Forward search over title, keys, and body.

        An empty query browses the notebook by recency (newest ``updated`` first).
        """
        normalized_terms = normalize_terms(list(terms or []))
        if not normalized_terms:
            notes = sorted(self.notes, key=lambda note: (note.updated or note.id, note.id), reverse=True)
            return notes[: max(0, int(limit))]

        scored: List[Tuple[int, str, str, Note]] = []
        for note in self.notes:
            score = (
                3 * score_text(note.title, normalized_terms)
                + 2 * score_text(" ".join(note.keys), normalized_terms)
                + score_text(note.body, normalized_terms)
            )
            if score <= 0:
                continue
            scored.append((score, note.updated or note.id, note.id, note))
        scored.sort(key=lambda item: item[:3], reverse=True)
        return [item[3] for item in scored[: max(0, int(limit))]]


class NoteStore:
    """Store notes as one markdown file per note under a flat directory.

    Files use readable titles. Private metadata maps each stable id to its
    current filename. Legacy id-prefixed files migrate on the next write.

    Nothing that changes on read is written back into a note file, so note
    files stay stable, diffable, and safe to hand-edit.
    """

    def __init__(self, notes_dir: str) -> None:
        self.root = Path(notes_dir).expanduser()
        self._write_lock = asyncio.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: tuple[tuple, NoteSnapshot] | None = None

    # ------------------------------------------------------------------
    # Id / path helpers
    # ------------------------------------------------------------------

    def _metadata_paths(self, note_id: str) -> tuple[Path, Path]:
        if not re.fullmatch(r"\d{12}", note_id):
            raise ValueError("Invalid note id")
        meta = self.root / ".metadata" / (note_id + ".json")
        return meta, meta.with_suffix(".pending")

    @staticmethod
    def _record(path: Path) -> dict:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.warning("Cannot read note metadata: %s", path.name)
            return {}
        return record if isinstance(record, dict) else {}

    def _record_path(self, record: dict) -> Path | None:
        name = record.get("filename")
        if (not isinstance(name, str) or not name.endswith(".md") or name.startswith(".")
                or Path(name).name != name or "\x00" in name):
            return None
        path = self.root / name
        return path if not path.is_symlink() and path.is_file() else None

    def _existing_path(self, note_id: str) -> Path | None:
        meta, pending = self._metadata_paths(note_id)
        for record in (pending, meta):
            path = self._record_path(self._record(record))
            if path:
                return path
        for path in self.root.glob(f"{note_id}*.md"):
            if _ID_PATTERN.match(path.name) and not path.is_symlink() and path.is_file():
                return path
        return None

    def _title_path(self, title: str, current: Path | None = None) -> Path:
        stem = _UNSAFE_FILENAME.sub("-", self._clean_line(title)).strip(" .-") or "Note"
        # Reserve room for a collision suffix and the extension, even on exFAT.
        stem = stem.encode()[:230].decode(errors="ignore").rstrip(" .")
        if _ID_PATTERN.match(stem + ".md") or re.fullmatch(
            r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", stem
        ):
            stem = "_" + stem

        def key(name: str) -> str:
            return unicodedata.normalize("NFC", name).casefold()

        taken = {key(p.name) for p in self.root.iterdir() if p != current}
        name = stem + ".md"
        suffix = 2
        while key(name) in taken:
            name = f"{stem} ({suffix}).md"
            suffix += 1
        return self.root / name

    def path_for(self, note_id: str, title: str = "") -> Path:
        """Resolve a stable id without using the title as an identity."""
        return self._existing_path(note_id) or self._title_path(title or note_id)

    def next_id(self, now: Optional[datetime] = None, *, reserved: Collection[str] = ()) -> str:
        """Return an unused 12-digit id, walking forward on collision."""
        stamp = (now or datetime.now()).replace(second=0, microsecond=0)
        existing = self._existing_ids_sync()
        while True:
            candidate = stamp.strftime("%Y%m%d%H%M")
            # A surviving backlink must never start pointing to a new decision.
            if candidate not in existing and candidate not in reserved and not self._archive_path(candidate).exists():
                return candidate
            stamp += timedelta(minutes=1)

    def _existing_ids_sync(self) -> set[str]:
        ids: set[str] = set()
        if not self.root.exists():
            return ids
        for path in (self.root / ".metadata").glob("*"):
            if path.suffix in (".json", ".pending") and re.fullmatch(r"\d{12}", path.stem):
                ids.add(path.stem)
        for path in self.root.glob("*.md"):
            match = _ID_PATTERN.match(path.name)
            if match:
                ids.add(match.group(1))
        return ids

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def snapshot(self) -> NoteSnapshot:
        """Read one consistent notebook view for a compound query."""
        return await asyncio.to_thread(self._load_snapshot)

    async def list_notes(self) -> List[Note]:
        return list((await self.snapshot()).notes)

    async def read(self, note_id: str) -> Optional[Note]:
        return (await self.snapshot()).read(note_id) if str(note_id or "").strip() else None

    async def backlinks(self, note_id: str) -> List[Note]:
        """Return notes linking to *note_id*."""
        normalized = str(note_id or "").strip()
        if not normalized:
            return []
        notes = await self.list_notes()
        return [note for note in notes if normalized in note.links]

    async def neighbours(self, note: Note, limit: int = 3) -> List[Note]:
        return (await self.snapshot()).neighbours(note, limit)

    async def recall(self, text: str, limit: Optional[int] = 4) -> List[Note]:
        return (await self.snapshot()).recall(text, limit) if str(text or "").strip() else []

    async def search(self, terms: Sequence[str], limit: int = 10) -> List[Note]:
        return (await self.snapshot()).search(terms, limit)

    async def count(self) -> int:
        return len((await self.snapshot()).notes)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def create(self, note: Note) -> Note:
        """Assign an id and write the note, holding one lock across both.

        Allocating the id outside the lock would let two notes written in the
        same minute claim the same id, and the second write would silently
        replace the first.
        """
        async with self._write_lock:
            prepared = self.normalize(replace(note, id=self.next_id()))
            await asyncio.to_thread(self._save, prepared)
            self._cache = None
        logger.debug("Created note %s (%d chars)", prepared.id, len(prepared.body))
        return prepared

    async def write(self, note: Note) -> Path:
        """Write (overwrite) one note atomically. The note must already have an id."""
        if not re.fullmatch(r"\d{12}", note.id):
            raise ValueError("A note needs a 12-digit id")
        async with self._write_lock:
            path = await asyncio.to_thread(self._save, self.normalize(note))
            self._cache = None
        logger.debug("Wrote note %s (%d chars)", note.id, len(note.body))
        return path

    def _archive_path(self, note_id: str) -> Path:
        return self.root / ".archive" / f"{note_id}.json"

    async def retire(self, original: Note, messages: list[int]) -> None:
        """Remove an obsolete conclusion from recall only after preserving its evidence."""
        async with self._write_lock:
            note_id = original.id
            note = await self.read(note_id)
            if note is None and self._existing_path(note_id) is not None:
                raise OSError(f"Cannot read note {note_id} before retirement")
            if note is not None:
                # Other retirements in this batch can remove links from the snapshot.
                if replace(note, links=original.links) != original:
                    logger.warning("Skipping retirement of revised note %s", note_id)
                    return
                archive = {"note": original.to_dict(), "retired_by": messages}
                data = json.dumps(archive, ensure_ascii=False, indent=2).encode("utf-8")
                await asyncio.to_thread(atomic_write_bytes, self._archive_path(note_id), data)
            # Replay may find only metadata after an interrupted unlink.
            await self._delete_locked(note_id)

    async def delete(self, note_id: str) -> None:
        async with self._write_lock:
            await self._delete_locked(note_id)

    async def _delete_locked(self, note_id: str) -> None:
        path = self._existing_path(note_id)
        if path is not None:
            await asyncio.to_thread(delete_markdown, path)
        for meta in self._metadata_paths(note_id):
            await asyncio.to_thread(delete_markdown, meta)
        self._cache = None

    # ------------------------------------------------------------------
    # Normalization
    # ------------------------------------------------------------------

    @classmethod
    def normalize(cls, note: Note) -> Note:
        """Clamp a note to the schema so bad input cannot corrupt the store."""
        today = date.today().isoformat()
        return Note(
            id=str(note.id or "").strip(),
            title=cls._clean_line(note.title)[:MAX_TITLE_CHARS],
            body=str(note.body or "").strip()[:MAX_BODY_CHARS],
            keys=cls._clean_list(note.keys, MAX_KEYS, min_chars=MIN_KEY_CHARS),
            links=tuple(link for link in cls._clean_ids(
                [*note.links, *_WIKI_LINK_PATTERN.findall(note.body)]
            ) if link != note.id),
            source=read_source(note.source, str(note.body or "").strip()[:MAX_BODY_CHARS]),
            updated=cls._clean_line(note.updated) or today,
        )

    @staticmethod
    def _clean_line(value: Any) -> str:
        return " ".join(str(value or "").split())

    @classmethod
    def _clean_list(cls, values: Any, max_items: int, min_chars: int = 1) -> Tuple[str, ...]:
        if isinstance(values, str):
            values = [values]
        cleaned: List[str] = []
        seen: set[str] = set()
        for value in values or []:
            normalized = cls._clean_line(value)
            if len(normalized) < min_chars:
                continue
            folded = normalized.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            cleaned.append(normalized)
            if len(cleaned) >= max_items:
                break
        return tuple(cleaned)

    @staticmethod
    def _clean_ids(values: Any) -> Tuple[str, ...]:
        if isinstance(values, (str, int)):
            values = [values]
        cleaned: List[str] = []
        for value in values or []:
            text = str(value or "").strip()
            match = re.fullmatch(r"\d{12}", text)
            if match and text not in cleaned:
                cleaned.append(text)
        return tuple(cleaned)

    # ------------------------------------------------------------------
    # Render / parse
    # ------------------------------------------------------------------

    @staticmethod
    def _paragraph_id(text: str) -> str:
        # Positions change on hand edits. Never transfer evidence to new text.
        return hashlib.blake2s(text.encode(), digest_size=16).hexdigest()

    @staticmethod
    def _render(note: Note) -> str:
        header = {"title": note.title, "keys": list(note.keys)}
        try:
            header["updated"] = date.fromisoformat(note.updated)
        except ValueError:
            header["updated"] = note.updated
        metadata = yaml.safe_dump(header, sort_keys=False, allow_unicode=True,
                                  default_flow_style=None, width=4096)
        return f"---\n{metadata}---\n\n{note.body}\n"

    def _save(self, note: Note) -> Path:
        current = self._existing_path(note.id)
        path = self._title_path(note.title, current)
        text = self._render(note)
        evidence = dict(note.source)
        if "claims" in evidence:
            evidence.pop("messages", None)
            evidence["refs"] = {self._paragraph_id(part): ids
                                for part, ids in evidence.pop("claims").items()}
        record = {"filename": path.name, "digest": self._paragraph_id(text),
                  "links": note.links, "evidence": evidence}
        meta, pending = self._metadata_paths(note.id)
        if pending.exists() and current:
            previous = self._record(pending)
            if previous.get("digest") == self._paragraph_id(current.read_text(encoding="utf-8")):
                os.replace(pending, meta)
                sync_directory(meta.parent)
        # Stage the new name first. If interrupted during a rename, the file
        # exists at exactly one of the two paths. Its digest selects evidence.
        write_markdown(pending, json.dumps(record, separators=(",", ":")))
        if current and current.name != path.name:
            current.rename(path)
            sync_directory(self.root)
        write_markdown(path, text)
        os.replace(pending, meta)
        sync_directory(meta.parent)
        return path

    def _metadata(self, note_id: str, text: str) -> dict:
        meta, pending = self._metadata_paths(note_id)
        digest = self._paragraph_id(text)
        for candidate in (pending, meta):
            record = self._record(candidate)
            if (not isinstance(record, dict) or not isinstance(record.get("evidence"), dict)
                    or not isinstance(record.get("digest"), str)):
                continue
            if record.get("digest") == digest:
                return record
            if candidate == meta:
                # A hand edit cannot inherit document-wide permissions. Only
                # unchanged paragraphs can still match their own evidence.
                return {"evidence": {"refs": record["evidence"].get("refs", {})}}
        return {}

    def _parse(self, path: Path, text: str, note_id: str = "") -> Optional[Note]:
        """Read managed Markdown and legacy notes with inline or filename ids."""
        match = _ID_PATTERN.match(path.name)
        fallback_id = match.group(1) if match else ""

        frontmatter, body = split_frontmatter(text, "Note")
        if not isinstance(frontmatter, dict):
            frontmatter = {}

        managed = bool(note_id)
        note_id = note_id or str(frontmatter.get("id") or fallback_id or "").strip()
        if not re.fullmatch(r"\d{12}", note_id):
            logger.warning("Skipping note without a usable id: %s", path.name)
            return None

        metadata = frontmatter
        if managed or (fallback_id and not {"id", "source", "evidence", "links"}.intersection(frontmatter)):
            metadata = self._metadata(note_id, text)
        links = metadata.get("links")
        links = list(links) if isinstance(links, list) else []
        links.extend(_WIKI_LINK_PATTERN.findall(body))

        title = frontmatter.get("title") or self._title_from_body(body) or note_id
        raw_keys = [str(key) for key in (frontmatter.get("keys") or [])]
        source = metadata.get("evidence", metadata.get("source"))
        if isinstance(source, dict) and "refs" in source:
            refs = source.pop("refs")
            refs = refs if isinstance(refs, dict) else {}
            source["claims"] = {text: refs[key] for text in claim_paragraphs(body)
                                if (key := self._paragraph_id(text)) in refs}
        note = Note(
            id=note_id,
            title=str(title),
            body=body,
            keys=tuple(raw_keys),
            links=tuple(str(link) for link in links),
            source=source if isinstance(source, Mapping) else {},
            updated=str(frontmatter.get("updated") or ""),
        )
        normalized = self.normalize(note)
        if normalized.is_empty:
            return None
        return normalized

    @staticmethod
    def _title_from_body(body: str) -> str:
        for line in str(body or "").splitlines():
            text = line.strip().lstrip("#").strip()
            if text:
                return text[:MAX_TITLE_CHARS]
        return ""

    # ------------------------------------------------------------------
    # Sync I/O primitives
    # ------------------------------------------------------------------

    def _load_snapshot(self) -> NoteSnapshot:
        signature = self._signature_sync()
        cached = self._cache
        if cached is not None and signature == cached[0]:
            return cached[1]

        by_name: dict[str, str] = {}
        for record in (self.root / ".metadata").glob("*"):
            if record.suffix not in (".json", ".pending") or not re.fullmatch(r"\d{12}", record.stem):
                continue
            path = self._record_path(self._record(record))
            if path:
                by_name[path.name] = record.stem
        notes: List[Note] = []
        for path in sorted(self.root.glob("*.md")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                logger.warning("Failed to read note %s: %s", path.name, exc)
                continue
            note = self._parse(path, text, by_name.get(path.name, ""))
            if note is not None:
                notes.append(note)
        notes.sort(key=lambda note: note.id, reverse=True)

        valid_ids = {note.id for note in notes}
        snapshot = NoteSnapshot(tuple(
            replace(note, links=tuple(link for link in note.links if link in valid_ids and link != note.id))
            for note in notes
        ))
        self._cache = (signature, snapshot)
        return snapshot

    def _signature_sync(self) -> Tuple[Any, ...]:
        """Cheap directory fingerprint: names plus mtimes, no file reads."""
        if not self.root.exists():
            return ()
        entries: List[Tuple[str, int, int, int]] = []
        try:
            for directory, suffixes in ((self.root, (".md",)), (self.root / ".metadata", (".json", ".pending"))):
                if not directory.is_dir():
                    continue
                with os.scandir(directory) as scanner:
                    for entry in scanner:
                        if not entry.name.endswith(suffixes) or not entry.is_file():
                            continue
                        stat = entry.stat()
                        entries.append((entry.name, stat.st_mtime_ns, stat.st_size, stat.st_ino))
        except OSError as exc:
            logger.warning("Failed to scan notes directory: %s", exc)
            return ()
        return tuple(sorted(entries))
