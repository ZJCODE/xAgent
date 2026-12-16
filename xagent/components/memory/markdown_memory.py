"""Markdown-file store for long-term diary memory."""

import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Literal, Optional, Tuple, cast

from xagent.utils.file_lock import finish_write

logger = logging.getLogger(__name__)

MemoryScope = Literal["daily", "weekly", "monthly", "yearly", "all"]

_TIME_SCOPES: tuple[str, ...] = ("daily", "weekly", "monthly", "yearly")
_VALID_SCOPES: set[str] = {*_TIME_SCOPES, "all"}


class MarkdownMemory:
    """Store diary memory as daily, weekly, monthly, and yearly markdown files.

    This class owns file layout and I/O only. Scheduling writes, generating
    summaries, and deciding what should be remembered live in higher layers.
    """

    def __init__(self, memory_dir: str) -> None:
        self.root = Path(memory_dir).expanduser()
        self._write_lock = asyncio.Lock()
        self._recent_cache = {}
        self._ensure_dirs_sync()

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def _daily_dir(self, target_date: date) -> Path:
        return self.root / "daily" / str(target_date.year) / f"{target_date.year}-{target_date.month:02d}"

    def daily_path(self, target_date: date) -> Path:
        return self._daily_dir(target_date) / f"{target_date.isoformat()}.md"

    def weekly_path(self, week_start: date, week_end: date) -> Path:
        return (
            self.root
            / "weekly"
            / str(week_start.year)
            / f"{week_start.isoformat()}_to_{week_end.isoformat()}.md"
        )

    def monthly_path(self, year: int, month: int) -> Path:
        return self.root / "monthly" / str(year) / f"{year}-{month:02d}.md"

    def yearly_path(self, year: int) -> Path:
        return self.root / "yearly" / f"{year}.md"

    # ------------------------------------------------------------------
    # Directory bootstrap (sync, called once in __init__)
    # ------------------------------------------------------------------

    def _ensure_dirs_sync(self) -> None:
        for sub in _TIME_SCOPES:
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Core write: append to daily
    # ------------------------------------------------------------------

    async def append_daily(self, content: str, target_date: Optional[date] = None) -> Path:
        """Append a diary entry to the daily markdown file.

        Each entry starts with a ``## YYYY-MM-DD HH:MM`` heading.
        """
        entry_date = target_date or date.today()
        path = self.daily_path(entry_date)

        # Ensure parent directory exists
        await self._mkdir(path.parent)

        block = self.daily_entry_block(content, entry_date)

        async with self._write_lock:
            await self._append_file(path, block)
        logger.debug("Appended daily entry: %s (%d chars)", path, len(content))
        return path

    @staticmethod
    def daily_entry_block(
        content: str,
        target_date: date,
        entry_time: Optional[datetime] = None,
    ) -> str:
        """Prepare the existing diary format without touching its daily file."""
        stamp = entry_time or datetime.now()
        heading = f"## {target_date.isoformat()} {stamp.hour:02d}:{stamp.minute:02d}"
        return f"\n{heading}\n\n{content.rstrip()}\n"

    # ------------------------------------------------------------------
    # Core read helpers
    # ------------------------------------------------------------------

    async def read_file(self, path: Path) -> str:
        """Read a single markdown file."""
        return await asyncio.to_thread(self._read_text_sync, path)

    async def read_recent_dailies(self, days: int = 3) -> List[Tuple[str, str]]:
        """Return ``[(date_str, content), ...]`` for the last *days* days,
        in chronological order (oldest first)."""
        return await asyncio.to_thread(self._recent_sync, days)

    def _recent_sync(self, days):
        today = date.today()
        previous, updated = self._recent_cache, {}
        results = []
        for offset in reversed(range(days)):
            entry_date = today - timedelta(days=offset)
            path = self.daily_path(entry_date)
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            cached = previous.get(path)
            text = cached[1] if cached and cached[0] == stamp else self._read_text_sync(path)
            if offset < 2:
                updated[path] = stamp, text
            if text.strip():
                results.append((entry_date.isoformat(), text))
        self._recent_cache = updated
        return results

    # ------------------------------------------------------------------
    # Summary write (overwrite)
    # ------------------------------------------------------------------

    async def write_summary(self, path: Path, content: str) -> Path:
        """Write (overwrite) a summary file (weekly / monthly / yearly)."""
        await self._mkdir(path.parent)
        async with self._write_lock:
            await self._write_file(path, content)
        logger.debug("Wrote summary: %s (%d chars)", path, len(content))
        return path

    # ------------------------------------------------------------------
    # Read by date range
    # ------------------------------------------------------------------

    async def search_date_range(
        self,
        start: str,
        end: Optional[str] = None,
    ) -> str:
        """Read all daily files within a date range and concatenate them.

        *start* and *end* are ``YYYY-MM-DD`` strings.  When *end* is ``None``
        only the single date is read.
        """
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end) if end else start_date

        if end_date < start_date:
            start_date, end_date = end_date, start_date

        parts: List[str] = []
        current = start_date
        while current <= end_date:
            path = self.daily_path(current)
            text = await self.read_file(path)
            if text.strip():
                parts.append(f"[daily {current.isoformat()}]\n{text.strip()}")
            current += timedelta(days=1)

        return "\n---\n".join(parts)

    # ------------------------------------------------------------------
    # List files
    # ------------------------------------------------------------------

    async def list_files(self, scope: MemoryScope | str = "all") -> List[str]:
        """List memory entries as coordinate labels (no filesystem paths)."""
        scope = self._normalize_scope(scope)
        return await asyncio.to_thread(self._list_files_many_sync, self._scope_roots(scope))

    # ------------------------------------------------------------------
    # Week helpers (ISO week: Monday–Sunday)
    # ------------------------------------------------------------------

    @staticmethod
    def week_range_for(target_date: date) -> Tuple[date, date]:
        """Return (monday, sunday) of the ISO week containing *target_date*."""
        monday = target_date - timedelta(days=target_date.weekday())
        sunday = monday + timedelta(days=6)
        return monday, sunday

    # ------------------------------------------------------------------
    # Scope helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_scope(scope: MemoryScope | str) -> MemoryScope:
        if scope in _VALID_SCOPES:
            return cast(MemoryScope, scope)
        return "all"

    def _scope_roots(self, scope: MemoryScope | str) -> List[Path]:
        normalized_scope = self._normalize_scope(scope)
        if normalized_scope == "all":
            return [self.root / scope_name for scope_name in _TIME_SCOPES]
        return [self.root / normalized_scope]

    def _label_for_path(self, path: Path) -> str:
        """Return a memory coordinate label relative to ``self.root``."""
        try:
            relative = path.resolve().relative_to(self.root.resolve())
        except ValueError:
            return "[memory]"

        parts = relative.parts
        if not parts:
            return "[memory]"

        scope = parts[0]
        stem = relative.stem

        if scope == "daily":
            return f"[daily {stem}]"
        if scope == "weekly" and "_to_" in stem:
            start, end = stem.split("_to_", 1)
            return f"[weekly {start} to {end}]"
        if scope == "monthly":
            return f"[monthly {stem}]"
        if scope == "yearly":
            return f"[yearly {stem}]"
        return "[memory]"

    # ------------------------------------------------------------------
    # Internal I/O primitives (stdin-pipe based for safety)
    # ------------------------------------------------------------------

    @staticmethod
    async def _mkdir(path: Path) -> None:
        await asyncio.to_thread(path.mkdir, parents=True, exist_ok=True)

    @staticmethod
    async def _append_file(path: Path, content: str) -> None:
        """Append *content* to *path*."""
        await finish_write(asyncio.to_thread(MarkdownMemory._append_file_sync, path, content), logger=logger)

    @staticmethod
    async def _write_file(path: Path, content: str) -> None:
        """Overwrite *path*."""
        await finish_write(asyncio.to_thread(MarkdownMemory._write_file_sync, path, content), logger=logger)

    @staticmethod
    def _read_text_sync(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    @staticmethod
    def _append_file_sync(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(content)

    @staticmethod
    def _write_file_sync(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _list_files_sync(self, search_dir: Path) -> List[str]:
        if not search_dir.exists():
            return []
        labels = [
            self._label_for_path(path)
            for path in search_dir.rglob("*.md")
            if path.is_file()
        ]
        return sorted(set(labels))

    def _list_files_many_sync(self, search_dirs: List[Path]) -> List[str]:
        labels: list[str] = []
        for search_dir in search_dirs:
            labels.extend(self._list_files_sync(search_dir))
        return sorted(set(labels))
