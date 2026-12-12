"""Per-person relationship cards grounded in original experience records.

This class owns file layout and I/O only. Deciding *what* a relationship
contains and *when* to update it lives in higher layers (journal service and
memory handler), mirroring how :class:`MarkdownMemory` separates storage from
policy.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import NAMESPACE_URL, uuid5

import yaml

from ...integrations.channels import MESSAGING_ADAPTERS

from .markdown_files import claim_paragraphs, delete_markdown, message_ids, read_source, split_frontmatter, write_markdown

logger = logging.getLogger(__name__)

_SLUG_UNSAFE = re.compile(r"[^a-zA-Z0-9._-]+")
_GENERIC_DISPLAY_NAMES = frozenset({
    "weixin user",
    "wechat user",
    "unknown",
})
_CHANNEL_CONTACT_LABELS = {
    **{name: f"{name.capitalize()} contact" for name in MESSAGING_ADAPTERS},
    "wechat": "Weixin contact",
    "api": "API contact",
    "voice": "Voice contact",
}
_IDENTITY_CHANNELS = frozenset(_CHANNEL_CONTACT_LABELS)


def human_display_name(value: Any, *, user_id: str = "", key: str = "") -> str:
    """Return a personal name, or empty when the value is missing or an id."""
    name = str(value or "").strip()
    if not name:
        return ""
    if user_id and name == str(user_id).strip():
        return ""
    if key and name == str(key).strip():
        return ""
    if name.lower() in _GENERIC_DISPLAY_NAMES:
        return ""
    channel, separator, rest = name.partition(":")
    if separator and channel in _IDENTITY_CHANNELS and rest.strip():
        return ""
    return name


def anonymous_contact_label(channel: str = "") -> str:
    """Fallback header when a card has no personal name yet."""
    return _CHANNEL_CONTACT_LABELS.get((channel or "").strip().lower(), "contact")


def format_speaker_label(user_id: str = "", display_name: str = "") -> str:
    """Return ``Name(id)`` when both are known, otherwise whichever exists."""
    stable_id = str(user_id or "").strip()
    name = human_display_name(display_name, user_id=stable_id)
    if name and stable_id and name != stable_id:
        return f"{name}({stable_id})"
    return name or stable_id


def speaker_address_name(user_id: str = "", display_name: str = "") -> str:
    """Name to call this person in prompts and replies.

    ``Name(id)`` is a transcript marker. Gluing the id into ``Current speaker``
    makes the model treat the whole blob as metadata it must not mention, then
    claim it does not know them.
    """
    stable_id = str(user_id or "").strip()
    return human_display_name(display_name, user_id=stable_id) or stable_id


@dataclass(frozen=True)
class RelationshipClaim:
    id: str
    body: str
    messages: tuple[int, ...]

    def to_dict(self) -> dict:
        return {"id": self.id, "body": self.body, "messages": list(self.messages)}

    @classmethod
    def from_dict(cls, record: dict) -> RelationshipClaim:
        if not isinstance(record, dict) or set(record) != {"id", "body", "messages"}:
            raise ValueError("A stored relationship claim requires id, body and messages.")
        for key in ("id", "body"):
            if not isinstance(record[key], str) or not record[key].strip():
                raise ValueError(f"Invalid relationship claim {key}.")
        refs = record["messages"]
        if not isinstance(refs, list) or any(type(i) is not int or i <= 0 for i in refs):
            raise ValueError("Invalid relationship claim messages.")
        return cls(record["id"], record["body"], tuple(sorted(set(refs))))


def _legacy_claims(key: str, body: str, source: dict) -> tuple[tuple[RelationshipClaim, ...], dict]:
    """Give unchanged legacy paragraphs repeatable IDs until the first structured write."""
    source = source if isinstance(source, dict) else {}
    provenance = read_source(source, body)
    citations = provenance.get("claims", {})
    claims = []
    occurrences: dict[str, int] = {}
    for text in claim_paragraphs(body):
        occurrence = occurrences.get(text, 0)
        occurrences[text] = occurrence + 1
        claim_id = uuid5(NAMESPACE_URL, f"xagent:relationship/{key}\0{text}\0{occurrence}").hex
        claims.append(RelationshipClaim(claim_id, text, tuple(citations.get(text, []))))

    legacy = {}
    if provenance.get("diary"):
        legacy["diary"] = provenance["diary"]
    # A manually edited legacy paragraph may no longer match its citation key.
    # Keep those references at document scope without guessing an attribution.
    refs = set(message_ids(source.get("messages")))
    refs.difference_update(i for claim in claims for i in claim.messages)
    raw_claims = source.get("claims")
    if isinstance(raw_claims, dict):
        for text, identifiers in raw_claims.items():
            if text not in citations:
                refs.update(message_ids(identifiers))
    refs.update(message_ids(source.get("legacy_messages")))
    if refs:
        legacy["messages"] = sorted(refs)
    return tuple(claims), legacy


@dataclass(frozen=True, init=False)
class RelationshipCard:
    """Ordered claim records. body and source are compatibility views for prose readers."""

    key: str
    claims: tuple[RelationshipClaim, ...]
    display_name: str
    channel: str
    user_id: str
    updated: str
    legacy_source: dict

    def __init__(
        self, key: str, body: str = "", display_name: str = "", channel: str = "",
        user_id: str = "", updated: str = "", source: Optional[dict] = None, *,
        claims: Sequence[RelationshipClaim | dict] | None = None, legacy_source: Optional[dict] = None,
    ) -> None:
        if claims is None:
            claims, legacy_source = _legacy_claims(key, body, source or {})
        else:
            if body or source or not isinstance(claims, (list, tuple)):
                raise ValueError("Structured relationship cards require a single claims list.")
            claims = tuple(c if isinstance(c, RelationshipClaim) else RelationshipClaim.from_dict(c) for c in claims)
            if len({c.id for c in claims}) != len(claims):
                raise ValueError("Duplicate relationship claim ID.")
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "claims", claims)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "user_id", user_id)
        object.__setattr__(self, "updated", updated)
        object.__setattr__(self, "legacy_source", read_source(legacy_source, ""))

    @property
    def body(self) -> str:
        return "\n\n".join(claim.body for claim in self.claims)

    @property
    def source(self) -> dict:
        citations = {c.body: list(c.messages) for c in self.claims if c.messages}
        if not citations:
            return dict(self.legacy_source)
        refs = set(self.legacy_source.get("messages", []))
        for claim in self.claims:
            refs.update(claim.messages)
        source = {"claims": citations, "messages": sorted(refs)}
        if self.legacy_source.get("messages"):
            source["legacy_messages"] = list(self.legacy_source["messages"])
        if self.legacy_source.get("diary"):
            source["diary"] = list(self.legacy_source["diary"])
        return source

    @property
    def is_empty(self) -> bool:
        return not self.body.strip()


class RelationshipStore:
    """Store relationship cards as one markdown file per person.

    Files live under ``<root>/<channel>/``. YAML frontmatter holds metadata and
    ordered judgments. Older files carry their prose after the frontmatter.
    """

    def __init__(self, relationships_dir: str) -> None:
        self.root = Path(relationships_dir).expanduser()
        self._last_card = None
        binding_file = self.root / "bindings.yaml"
        self.bindings = yaml.safe_load(binding_file.read_text(encoding="utf-8")) if binding_file.exists() else {}
        if not isinstance(self.bindings, dict) or any(
            not isinstance(key, str) or not isinstance(target, str)
            or not all(self.split_key(key)) or not all(self.split_key(target))
            or target in self.bindings for key, target in self.bindings.items()
        ):
            raise ValueError("Relationship bindings must map channel:user_id directly to a primary channel:user_id")
        self._write_lock = asyncio.Lock()
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Key / path helpers
    # ------------------------------------------------------------------

    @staticmethod
    def make_key(channel: Optional[str], user_id: Optional[str]) -> str:
        """Build the stable person key from channel and user id."""
        safe_channel = (channel or "unknown").strip() or "unknown"
        safe_user = (user_id or "unknown").strip() or "unknown"
        return f"{safe_channel}:{safe_user}"

    @staticmethod
    def split_key(key: str) -> Tuple[str, str]:
        """Split a person key back into ``(channel, user_id)``."""
        channel, _, user_id = key.partition(":")
        return channel, user_id

    @staticmethod
    def _safe_segment(value: str) -> str:
        sanitized = _SLUG_UNSAFE.sub("_", value.strip()).strip("_") or "unknown"
        return sanitized[:64]

    def primary_key(self, key: str) -> str:
        return self.bindings.get(key, key)

    def card_path(self, key: str) -> Path:
        primary = self.primary_key(key)
        channel, _ = self.split_key(primary)
        folder = self._safe_segment(channel).strip(".") or "unknown"
        digest = hashlib.sha256(primary.encode("utf-8")).hexdigest()
        return self.root / folder / f"~{digest}.md"

    def _owned_text(self, path: Path, primary: str) -> str:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return ""
        stamp = (path, primary, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        cached = self._last_card
        if cached and cached[0] == stamp:
            return cached[1]
        text = self._read_text_sync(path)
        if not text:
            return ""
        meta, _ = split_frontmatter(text, "Relationship")
        if meta.get("key") != primary:
            return ""
        # Only cache the source text. The turn still validates each claim against live evidence.
        self._last_card = stamp, text
        return text

    async def read_card(self, key: str) -> Optional[RelationshipCard]:
        primary = self.primary_key(key)
        text = await asyncio.to_thread(self._owned_text, self.card_path(primary), primary)
        return self.parse(text, primary) if text else None

    async def read_cards(self, keys: List[str]) -> List[RelationshipCard]:
        """Read multiple cards, preserving order and skipping missing ones."""
        cards: List[RelationshipCard] = []
        seen: set[str] = set()
        for key in keys:
            key = self.primary_key(key)
            if not key or key in seen:
                continue
            seen.add(key)
            card = await self.read_card(key)
            if card is not None and not card.is_empty:
                cards.append(card)
        return cards

    async def list_keys(self) -> List[str]:
        """List the person keys of all stored cards."""
        paths = await asyncio.to_thread(self._list_paths_sync, self.root)
        keys: List[str] = []
        for path in paths:
            text = await asyncio.to_thread(self._read_text_sync, path)
            meta, _ = split_frontmatter(text, "Relationship")
            key = str(meta.get("key") or "").strip()
            if key:
                keys.append(key)
        return list(dict.fromkeys(keys))

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def write_card(self, card: RelationshipCard) -> Path:
        """Write (overwrite) a person's relationship card atomically."""
        path = self.card_path(card.key)
        if self.primary_key(card.key) != card.key:
            key = self.primary_key(card.key)
            channel, user_id = self.split_key(key)
            card = replace(card, key=key, channel=channel, user_id=user_id)
        rendered = self._render(card)
        async with self._write_lock:
            await asyncio.to_thread(write_markdown, path, rendered)
        logger.debug("Wrote relationship card: %s (%d chars)", path, len(card.body))
        return path

    async def delete_card(self, key: str) -> None:
        async with self._write_lock:
            primary = self.primary_key(key)
            path = self.card_path(primary)
            if await asyncio.to_thread(self._owned_text, path, primary):
                await asyncio.to_thread(delete_markdown, path)

    # ------------------------------------------------------------------
    # Render / parse
    # ------------------------------------------------------------------

    def _render(self, card: RelationshipCard) -> str:
        updated = card.updated or date.today().isoformat()
        frontmatter: Dict[str, Any] = {"key": card.key}
        name = human_display_name(card.display_name, user_id=card.user_id, key=card.key)
        if name:
            frontmatter["name"] = name
        frontmatter["updated"] = updated
        frontmatter["claims"] = [claim.to_dict() for claim in card.claims]
        if card.legacy_source:
            frontmatter["legacy_source"] = card.legacy_source
        header = yaml.safe_dump(
            frontmatter,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        return f"---\n{header}\n---\n"

    @classmethod
    def parse(cls, text: str, key: str = "") -> RelationshipCard:
        meta, body = split_frontmatter(text, "Relationship")
        resolved_key = str(meta.get("key") or key).strip() or key
        channel, user_id = cls.split_key(resolved_key)
        if "claims" in meta:
            if not isinstance(meta["claims"], list) or body:
                raise ValueError("Expected relationship judgments in the claims list.")
            content = {"claims": meta["claims"], "legacy_source": meta.get("legacy_source")}
        else:
            content = {"body": body, "source": meta.get("source")}
        return RelationshipCard(
            key=resolved_key,
            **content,
            display_name=human_display_name(
                meta.get("name", ""),
                user_id=user_id,
                key=resolved_key,
            ),
            channel=channel,
            user_id=user_id,
            updated=str(meta.get("updated") or "").strip(),
        )

    # ------------------------------------------------------------------
    # Sync I/O primitives
    # ------------------------------------------------------------------

    @staticmethod
    def _read_text_sync(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    @staticmethod
    def _list_paths_sync(search_dir: Path) -> List[Path]:
        if not search_dir.exists():
            return []
        return sorted(path for path in search_dir.rglob("*.md") if path.is_file())
