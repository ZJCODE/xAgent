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
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ...integrations.channels import MESSAGING_ADAPTERS

from .markdown_files import delete_markdown, split_frontmatter, write_markdown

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
class RelationshipCard:
    """A private, editable portrait of one person."""

    key: str
    body: str = ""
    display_name: str = ""
    channel: str = ""
    user_id: str = ""
    updated: str = ""

    @classmethod
    def from_record(cls, record: dict) -> RelationshipCard:
        """Read plain portraits and pre-upgrade files or pending writes without mutating them."""
        key = record["key"]
        channel, _, user_id = key.partition(":")
        body = record.get("body", "")
        if "claims" in record:
            claims = record["claims"]
            if body or not isinstance(claims, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("body"), str)
                or not row["body"].strip() for row in claims
            ):
                raise ValueError("Invalid legacy relationship card.")
            body = "\n\n".join(row["body"].strip() for row in claims)
        return cls(
            key=key, channel=channel, user_id=user_id, body=body.strip(),
            display_name=human_display_name(record.get("display_name", ""), user_id=user_id, key=key),
            updated=str(record.get("updated") or "").strip(),
        )

    @property
    def is_empty(self) -> bool:
        return not self.body.strip()


class RelationshipStore:
    """Store relationship cards as one markdown file per person.

    Files live under ``<root>/<channel>/``. YAML holds identity and date.
    The Markdown body holds the complete impression.
    """

    def __init__(self, relationships_dir: str) -> None:
        self.root = Path(relationships_dir).expanduser()
        self._last_card = None
        self._name_cache = {}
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

    async def display_names(self) -> dict[str, set[str]]:
        """Index names, including collisions. Cache only file stamps and identity fields."""
        return await asyncio.to_thread(self._display_names_sync)

    def _display_names_sync(self):
        names = {}
        cache = {}
        for path in self._list_paths_sync(self.root):
            try:
                stat = path.stat()
                stamp = (path, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                saved = self._name_cache.get(stamp)
                if saved is not None:
                    key, name = saved
                else:
                    card = self.parse(self._read_text_sync(path))
                    key, name = card.key, card.display_name.casefold()
                if key and name and path == self.card_path(key):
                    names.setdefault(name, set()).add(self.primary_key(key))
                cache[stamp] = key, name
            except (OSError, ValueError, yaml.YAMLError):
                continue
        self._name_cache = cache
        return names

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
        header = yaml.safe_dump(
            frontmatter,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        return f"---\n{header}\n---\n\n{card.body.strip()}\n"

    @classmethod
    def parse(cls, text: str, key: str = "") -> RelationshipCard:
        meta, body = split_frontmatter(text, "Relationship")
        resolved_key = str(meta.get("key") or key).strip() or key
        return RelationshipCard.from_record({
            "key": resolved_key, "body": body, "display_name": meta.get("name", ""),
            "updated": meta.get("updated"), **({"claims": meta["claims"]} if "claims" in meta else {}),
        })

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
