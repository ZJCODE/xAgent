"""Memory context and a single worker for batch/age-based diary maintenance."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

from ...utils.file_lock import acquire_file_lock, finish_write, hold_file_lock
from ..config import AgentConfig
from ..context.budget import Entries
from ..experience import is_diary_trigger_message, is_memory_worthy, storage_cursor
from ..journal_commits import JournalCommitStore, JournalConflictError, atomic_write_bytes, digest, read_bytes
from ...schemas import Message

if TYPE_CHECKING:
    from ...components.memory import MarkdownMemory, Note, NoteStore, RelationshipStore
    from ...components.message import MessageStorage
    from ..journal import JournalLLMService

logger = logging.getLogger(__name__)


class MemoryHandler:
    """Manage diary context, durable commits and coalesced background maintenance."""

    RECENT_DAYS = AgentConfig.DIARY_CONTEXT_DAYS
    RECENT_MAX_CHARS = AgentConfig.MEMORY_RECENT_MAX_CHARS
    DEFAULT_JOURNAL_SOURCE_CHARS = 24000  # Soft per-batch source budget; records remain intact.
    EXISTING_TODAY_MAX_CHARS = 3600  # Recent context for detecting repeats.
    DIARY_OMITTED_NOTICE = "earlier diary omitted within recent window"
    _DIARY_HR_RE = re.compile(r"(?m)^---\s*$")
    _DIARY_ENTRY_HEADING_RE = re.compile(r"(?m)^## \d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?\s*$")
    SUBCONSCIOUS_SUMMARY_SCOPES = ("yearly", "monthly", "weekly")
    SUBCONSCIOUS_SUMMARY_CHARS_PER_SCOPE = 2000

    def __init__(
        self,
        memory: MarkdownMemory,
        llm_service: JournalLLMService,
        message_storage: MessageStorage,
        *,
        diary_write_batch: int,
        diary_context_days: Optional[int] = None,
        recent_max_chars: Optional[int] = None,
        max_journal_source_chars: Optional[int] = None,
        relationship_store: Optional["RelationshipStore"] = None,
        note_store: Optional["NoteStore"] = None,
    ) -> None:
        self.memory = memory
        self.llm_service = llm_service
        self.message_storage = message_storage
        from ...components.memory import NoteStore, RelationshipStore
        from ..memory_projection import MemoryProjector

        self.relationship_store = relationship_store or RelationshipStore(
            str(self.memory.root / AgentConfig.RELATIONSHIPS_DIRNAME)
        )
        self.note_store = note_store or NoteStore(str(self.memory.root / AgentConfig.NOTES_DIRNAME))
        self.diary_write_batch = self._positive_int(
            diary_write_batch,
            AgentConfig.DIARY_WRITE_BATCH,
        )
        self.diary_context_days = self._non_negative_int(diary_context_days, self.RECENT_DAYS)
        self.recent_max_chars = self._non_negative_int(recent_max_chars, self.RECENT_MAX_CHARS)
        self._explicit_recent_limit = recent_max_chars is not None
        self.window_overlap = min(
            max(1, int(self.diary_write_batch * AgentConfig.MEMORY_WINDOW_OVERLAP_RATIO)),
            AgentConfig.MEMORY_WINDOW_OVERLAP_MAX,
            self.diary_write_batch - 1,
        )
        self.max_journal_source_chars = self._positive_int(
            max_journal_source_chars,
            self.DEFAULT_JOURNAL_SOURCE_CHARS,
        )
        self.projector = MemoryProjector(
            self.memory.root, self.note_store, self.relationship_store,
            self.llm_service, source_chars=self.max_journal_source_chars,
        )
        self._maintenance_lock = asyncio.Lock()
        self._maintenance_task: Optional[asyncio.Task[None]] = None
        self._maintenance_requested = False
        self._pending_summaries: dict = {}
        self._journal_commits = JournalCommitStore(self.memory.root)
        self._last_maintenance: dict = {}
        self._receipt_error: Optional[str] = None
        self._cursor_error: Optional[str] = None
        self._last_processed_message_id = 0
        try:
            self._last_processed_message_id = self._read_state_sync()
        except (ValueError, OSError) as exc:
            self._cursor_error = str(exc)
        self._verified_cursor = 0

    # ------------------------------------------------------------------
    # Context retrieval (injected into system prompt every turn)
    # ------------------------------------------------------------------

    async def get_recent_context(self, days: int | None = None) -> str:
        """Read the last *days* daily files and return them as a single string.

        This is injected verbatim into the system prompt so the model always
        has recent diary context without needing a tool call.
        """
        shared_budget = days is None and not self._explicit_recent_limit
        days = self.diary_context_days if days is None else self._non_negative_int(days, self.diary_context_days)
        if days <= 0:
            return ""

        entries = await self.memory.read_recent_dailies(days=days)
        if not entries:
            return ""

        sections = [
            (date_str, content.strip())
            for date_str, content in entries
            if content.strip()
        ]
        if not sections:
            return ""
        diary_entries = [
            entry
            for _, content in sections
            for entry in self._split_diary_entries(content)
        ]
        if shared_budget:
            return Entries(diary_entries, "\n\n", newest_last=True)
        if self.recent_max_chars <= 0:
            return self._join_diary_entries(diary_entries)
        return self._trim_recent_diary_entries(diary_entries, self.recent_max_chars)

    @classmethod
    def _split_diary_entries(cls, content: str) -> list[str]:
        """Split a daily file into whole ``## YYYY-MM-DD HH:MM`` entries.

        Standalone ``---`` rules are ignored; they are leftover separators, not
        part of the diary body.
        """
        text = cls._DIARY_HR_RE.sub("", content or "")
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if not text:
            return []
        matches = list(cls._DIARY_ENTRY_HEADING_RE.finditer(text))
        if not matches:
            return [text]
        entries: list[str] = []
        preamble = text[: matches[0].start()].strip()
        if preamble:
            entries.append(preamble)
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            entry = text[match.start():end].strip()
            if entry:
                entries.append(entry)
        return entries

    @classmethod
    def _join_diary_entries(cls, entries: list[str]) -> str:
        return "\n\n".join(entry.strip() for entry in entries if entry.strip())

    @classmethod
    def _trim_recent_diary_entries(cls, entries: list[str], max_chars: int) -> str:
        """Keep the newest whole diary entries within *max_chars*."""
        if not entries:
            return ""

        max_chars = max(0, int(max_chars))
        if max_chars <= 0:
            return cls._join_diary_entries(entries)

        kept: list[str] = []
        omitted_earlier = False
        for entry in reversed(entries):
            trial = [entry, *kept]
            text = cls._join_diary_entries(trial)
            if not kept or len(text) <= max_chars:
                kept = trial
                if len(text) > max_chars:
                    omitted_earlier = True
                    break
                continue
            omitted_earlier = True
            break

        if len(kept) < len(entries):
            omitted_earlier = True

        parts: list[str] = []
        if omitted_earlier:
            parts.append(cls.DIARY_OMITTED_NOTICE)
        parts.append(cls._join_diary_entries(kept))
        return "\n\n".join(parts)

    async def get_subconscious_context(self, days: int | None = None) -> str:
        """Return memory context for subconscious turns.

        Subconscious thinking should stay grounded in the same diary stream as
        normal turns, but it benefits from a slightly wider time horizon than
        the recent daily window.
        """
        sections: list[str] = []

        summary_sections = await self._latest_summary_sections_for_subconscious()
        if summary_sections:
            sections.append("Longer-range diary summaries:\n" + "\n\n".join(summary_sections))

        recent = await self.get_recent_context(days=self.diary_context_days if days is None else days)
        if recent.strip():
            sections.append("Recent daily diary:\n" + recent.strip())

        return "\n\n".join(sections)

    async def _latest_summary_sections_for_subconscious(self) -> list[str]:
        sections: list[str] = []
        for scope in self.SUBCONSCIOUS_SUMMARY_SCOPES:
            try:
                paths = await self._list_summary_paths(scope)
            except Exception as exc:
                logger.warning("Failed to list %s memory summaries: %s", scope, exc, exc_info=True)
                continue

            for path in reversed(paths):
                try:
                    content = await self.memory.read_file(path)
                except Exception as exc:
                    logger.warning("Failed to read %s memory summary: %s", scope, exc, exc_info=True)
                    continue
                text = content.strip()
                if not text:
                    continue
                label = path.stem
                trimmed = self._trim_subconscious_summary(text)
                sections.append(f"[{scope}: {label}]\n{trimmed}")
                break
        return sections

    async def _list_summary_paths(self, scope: str) -> list[Path]:
        """Return real summary files for a scope.

        ``MarkdownMemory.list_files`` returns display labels, not paths, so
        subconscious context has to walk the scope directory itself.
        """
        scope_root = getattr(self.memory, "_scope_root", None)
        if callable(scope_root):
            root = Path(scope_root(scope))
        else:
            root = Path(self.memory.root) / scope
        def _collect() -> list[Path]:
            if not root.exists():
                return []
            return sorted(path for path in root.rglob("*.md") if path.is_file())

        return await asyncio.to_thread(_collect)

    @classmethod
    def _trim_subconscious_summary(cls, text: str) -> str:
        limit = max(1, int(cls.SUBCONSCIOUS_SUMMARY_CHARS_PER_SCOPE))
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "\n[summary truncated]"

    # ------------------------------------------------------------------
    # Journal maintenance
    # ------------------------------------------------------------------

    async def append_daily_entry(
        self,
        content: str,
        target_date: Optional[date] = None,
    ) -> Optional[Path]:
        """Append a direct diary entry (such as a subconscious thought) under the maintenance guard.

        Serializing direct appends with ``_maintenance_guard`` ensures:
        1. Any interrupted ``prepared`` commit receipt is recovered before appending.
        2. Direct appends never interleave between ``run_maintenance`` reading
           ``old_content`` (pre-LLM) and applying its CAS receipt (post-LLM),
           preventing false ``needs_review`` deadlocks.
        """
        note = str(content or "").strip()
        if not note:
            return None
        async with self._maintenance_guard():
            healthy, _ = await self._recover_pending_commit_locked()
            if not healthy:
                logger.warning(
                    "Skipping direct diary append because journal commit requires review"
                )
                return None
            return await self.memory.append_daily(note, target_date=target_date)

    def schedule_experience_write(
        self,
        messages: List[Message],
    ) -> None:
        """Schedule a journal maintenance check after meaningful new experience."""
        if not messages:
            return
        if any(is_memory_worthy(message) for message in messages):
            self.request_maintenance()

    async def run_maintenance(
        self, force: bool = False, trigger: str = "count"
    ) -> bool:
        """Run journal maintenance using persisted message history only.

        Args:
            force: When True, skip the unprocessed-message gate.
            trigger: ``"count"`` when triggered by accumulating enough messages;
                     or an explicit caller such as shutdown.
        """
        async with self._maintenance_guard():
            self._last_maintenance = {
                "status": "running", "trigger": trigger,
                "started_at": datetime.now().astimezone().isoformat(),
            }
            try:
                healthy, recovered = await self._recover_pending_commit_locked()
                if not healthy:
                    return False
                # Missing operational cursors must not rebuild history from
                # copied message + memory trees. Seed forward first so migrate
                # and projection inherit the same caught-up point.
                bootstrapped = await self._bootstrap_missing_journal_cursor_locked()
                await self.projector.ensure_initialized(
                    self._last_processed_message_id,
                    adopt_existing=bootstrapped,
                )
                if bootstrapped:
                    self._last_maintenance["status"] = "bootstrapped"
                    result = recovered
                else:
                    result = await self._run_maintenance_locked(
                        force=force, trigger=trigger, recovered=recovered
                    )
                # Catch up even when no new message window is due. Projection
                # failures never roll back diary commits or stop later ones.
                try:
                    receipt = await asyncio.to_thread(self._journal_commits.load)
                    if not receipt or receipt["status"] == "completed":
                        if await self.projector.project_messages(
                            self._last_processed_message_id, self.message_storage,
                            self.diary_write_batch, self._last_maintenance,
                        ):
                            self._maintenance_requested = True
                except Exception as exc:
                    self._last_maintenance["projection_error"] = str(exc)
                    logger.warning("Memory projection deferred: %s", exc, exc_info=True)
            except asyncio.CancelledError:
                self._last_maintenance["status"] = "interrupted"
                raise
            except Exception as exc:
                self._last_maintenance.update(status="failed", error=str(exc))
                logger.error("Journal maintenance failed: %s", exc, exc_info=True)
                return False
            else:
                if self._last_maintenance["status"] == "running":
                    self._last_maintenance["status"] = "completed" if result else "idle"
                return result
            finally:
                self._last_maintenance["finished_at"] = datetime.now().astimezone().isoformat()

    async def _run_maintenance_locked(
        self, force: bool = False, trigger: str = "count", recovered: bool = False
    ) -> bool:
        latest_message_id = await self.message_storage.get_latest_message_cursor()
        if latest_message_id <= 0:
            return recovered
        if latest_message_id <= self._last_processed_message_id:
            return recovered

        # Build a cursor-bounded window that starts window_overlap entries
        # before the last checkpoint (for diary continuity between adjacent
        # batches) and is capped at diary_write_batch (to bound the LLM budget
        # even when many messages accumulate between maintenance cycles).
        # Advancing the checkpoint to the batch end rather than to
        # latest_message_id ensures overflow messages are not dropped.
        start_exclusive = max(0, self._last_processed_message_id - self.window_overlap)
        end_inclusive = min(latest_message_id, start_exclusive + self.diary_write_batch)
        if end_inclusive <= 0:
            return False

        recent_messages = await self.message_storage.get_messages_in_cursor_range(
            start_exclusive=start_exclusive,
            end_inclusive=end_inclusive,
        )
        checkpoint = self._last_processed_message_id
        if not recent_messages:
            # Jump checkpoint forward.  If messages were deleted (id gap),
            # leap to just before latest so the next cycle catches real data
            # instead of inching forward one window at a time.
            today = date.today()
            old_content = await asyncio.to_thread(read_bytes, self.memory.daily_path(today))
            jump_to = max(end_inclusive, latest_message_id - self.diary_write_batch)
            await self._prepare_and_commit_window(
                today, old_content, "", start_exclusive, jump_to,
            )
            return False

        new_messages = [
            m for m in recent_messages
            if (storage_cursor(m.metadata) or 0) > checkpoint
        ]
        if new_messages and not force:
            should_flush, defer_reason = await self._should_flush_diary_window(
                new_messages,
                checkpoint=checkpoint,
                end_inclusive=end_inclusive,
                latest_message_id=latest_message_id,
            )
            if not should_flush:
                if defer_reason:
                    self._last_maintenance["deferred_by"] = defer_reason
                return recovered

        target_date, entry_time, clamped_end = self._select_window_date_and_clamp(
            new_messages,
            end_inclusive,
        )
        if clamped_end < end_inclusive:
            end_inclusive = clamped_end
            recent_messages = [
                m for m in recent_messages
                if (storage_cursor(m.metadata) or 0) <= end_inclusive
            ]

        old_content = await asyncio.to_thread(read_bytes, self.memory.daily_path(target_date))

        new_records = []
        for message in recent_messages:
            if not is_memory_worthy(message):
                continue
            record = message.to_experience_record()
            cursor = storage_cursor(record.get("metadata"))
            if cursor is not None and cursor <= checkpoint:
                record["already_journaled"] = True
            new_records.append(record)
        if not any(not record.get("already_journaled") for record in new_records):
            await self._prepare_and_commit_window(
                target_date, old_content, "", start_exclusive, end_inclusive,
            )
            return end_inclusive < latest_message_id

        batches = [batch for batch in self._split_records_for_source_budget(new_records)
                   if any(not record.get("already_journaled") for record in batch)]

        # All model slices belong to one cursor window. Stage them in memory
        # so a failure in a later slice never leaves an uncheckpointed append.
        page = old_content.decode("utf-8", errors="replace")
        # A return to an earlier decision after a change is worth recording.
        entries = self._split_diary_entries(page)
        previous = self._DIARY_ENTRY_HEADING_RE.sub("", entries[-1], count=1).strip() if entries else ""
        staged_bodies: list[str] = []
        staged_content = ""
        for batch in batches:
            body = await self._prepare_journal_entry(batch, target_date, page + staged_content)
            if body is None:
                self._last_maintenance["status"] = "failed"
                return False
            if body and " ".join(body.split()) != " ".join(previous.split()):
                previous = body
                staged_bodies.append(body)
                staged_content = self.memory.daily_entry_block(
                    "\n\n".join(staged_bodies),
                    target_date,
                    entry_time=entry_time,
                )

        if not await self._prepare_and_commit_window(
            target_date, old_content, staged_content, start_exclusive, end_inclusive,
        ):
            return False

        trigger_count = sum(1 for m in new_messages if (storage_cursor(m.metadata) or 0) <= end_inclusive and is_diary_trigger_message(m))
        logger.info(
            "Diary commit [trigger=%s] date=%s cursor %d→%d, %d msgs (%d substantive), %d slices → %d chars%s",
            trigger, target_date.isoformat(), start_exclusive, end_inclusive,
            len(new_records), trigger_count, len(batches), len(staged_content),
            " [no_entry]" if not staged_content else "",
        )

        return True

    async def _should_flush_diary_window(
        self,
        new_messages: List[Message],
        *,
        checkpoint: int,
        end_inclusive: int,
        latest_message_id: int,
    ) -> tuple[bool, Optional[str]]:
        """Decide whether pending messages should be journaled now.

        Combines substantive message counting (ignoring preface lines and
        empty attachment receipts) with an idle debounce so active work is not
        chopped mid-task, plus hard-backlog and max-wait fallbacks.
        """
        threshold = max(1, self.diary_write_batch - self.window_overlap)
        hard_multiplier = max(1, int(AgentConfig.DIARY_HARD_BATCH_MULTIPLIER))
        hard_cap = max(threshold, threshold * hard_multiplier)
        hard_cursor_gap = self.diary_write_batch * hard_multiplier

        pending_messages = list(new_messages)
        if end_inclusive < latest_message_id:
            probe_end = min(latest_message_id, checkpoint + hard_cursor_gap)
            if probe_end > end_inclusive:
                extra = await self.message_storage.get_messages_in_cursor_range(
                    start_exclusive=end_inclusive,
                    end_inclusive=probe_end,
                )
                pending_messages.extend(extra)

        trigger_messages = [m for m in pending_messages if is_diary_trigger_message(m)]
        now_ts = datetime.now().timestamp()
        max_wait = max(0, int(AgentConfig.DIARY_MAX_WAIT_SECONDS))
        idle_debounce = max(0, int(AgentConfig.DIARY_IDLE_DEBOUNCE_SECONDS))
        max_wait_idle = max(0, int(AgentConfig.DIARY_MAX_WAIT_IDLE_SECONDS))

        if not trigger_messages:
            # Routine-only backlog can advance once a full window accumulates;
            # preface/attachment-only tails wait for real turns or max_wait.
            has_memory_worthy = any(is_memory_worthy(m) for m in pending_messages)
            if not has_memory_worthy and latest_message_id - checkpoint >= threshold:
                return True, None
            if max_wait > 0:
                oldest = min(m.timestamp for m in pending_messages)
                if now_ts - oldest >= max_wait:
                    return True, None
            return False, None

        hard_reached = (
            len(trigger_messages) >= hard_cap
            or latest_message_id - checkpoint >= hard_cursor_gap
        )
        if hard_reached:
            return True, None

        newest_ts = max(m.timestamp for m in pending_messages)
        idle_elapsed = now_ts - newest_ts
        oldest_ts = min(m.timestamp for m in trigger_messages)
        wait_elapsed = now_ts - oldest_ts

        if len(trigger_messages) >= threshold:
            if idle_debounce <= 0 or idle_elapsed >= idle_debounce:
                return True, None
            return False, "idle_debounce"

        if max_wait > 0:
            if wait_elapsed >= max_wait:
                if (
                    max_wait_idle <= 0
                    or idle_elapsed >= max_wait_idle
                    or wait_elapsed >= max_wait + max_wait_idle
                ):
                    return True, None
                return False, "idle_debounce"
            oldest_dt = self._local_datetime(oldest_ts)
            if (
                oldest_dt is not None
                and oldest_dt.date() < date.today()
                and idle_elapsed >= max(idle_debounce, max_wait_idle)
            ):
                return True, None

        return False, None

    @staticmethod
    def _local_datetime(raw_timestamp: object) -> Optional[datetime]:
        if isinstance(raw_timestamp, datetime):
            return raw_timestamp
        if isinstance(raw_timestamp, (int, float)) and raw_timestamp > 0:
            try:
                return datetime.fromtimestamp(float(raw_timestamp))
            except (OverflowError, OSError, ValueError):
                return None
        return None

    @classmethod
    def _select_window_date_and_clamp(
        cls,
        new_messages: List[Message],
        end_inclusive: int,
    ) -> tuple[date, datetime, int]:
        """Resolve the local calendar date and entry timestamp for a window.

        If new messages cross midnight into a later day, clamp ``end_inclusive``
        to the last message on the first day so each day commits atomically to
        its own daily file.
        """
        target_date: Optional[date] = None
        last_dt: Optional[datetime] = None
        last_cursor: Optional[int] = None
        for message in new_messages:
            cursor = storage_cursor(message.metadata)
            dt = cls._local_datetime(message.timestamp)
            if dt is None:
                if cursor is not None:
                    last_cursor = cursor
                continue
            if target_date is None:
                target_date = dt.date()
            elif dt.date() != target_date:
                if last_cursor is not None:
                    return target_date, last_dt or datetime.now(), last_cursor
                break
            last_dt = dt
            if cursor is not None:
                last_cursor = cursor
        if target_date is None:
            now = datetime.now()
            return now.date(), now, end_inclusive
        return target_date, last_dt or datetime.now(), end_inclusive

    # ------------------------------------------------------------------
    # Relationship cards grounded in original experience records
    # ------------------------------------------------------------------

    async def get_relationship_context(
        self,
        speaker_keys: List[str],
        participant_keys: Optional[List[str]] = None,
        max_cards: Optional[int] = None,
        include_routing_id: bool = False,
    ) -> str:
        """Return rendered relationship cards for the given people.

        ``speaker_keys`` (the current speaker) are always included first;
        ``participant_keys`` (other people in the room) fill remaining budget.
        ``include_routing_id`` appends each person's ``user_id`` to the header
        for callers that need unambiguous person references. These references
        do not establish contact availability or permission to disclose.
        """
        ordered_keys: list[str] = []
        seen: set[str] = set()
        for key in [*(speaker_keys or []), *(participant_keys or [])]:
            normalized = (key or "").strip()
            if normalized and normalized not in seen:
                seen.add(normalized)
                ordered_keys.append(normalized)

        resolved_max = max_cards if max_cards is not None else AgentConfig.RELATIONSHIP_MAX_CARDS_PER_TURN
        resolved_max = max(1, resolved_max)
        ordered_keys = ordered_keys[:resolved_max]
        if not ordered_keys:
            return ""

        try:
            cards = await self.relationship_store.read_cards(ordered_keys)
            from ..context.audience import active_scope
            scope = active_scope.get()
            if scope is not None:
                cards = await scope.cards(cards)
        except Exception as exc:
            logger.warning("Failed to read relationship cards: %s", exc, exc_info=True)
            return ""

        if not cards:
            return ""

        from ...components.memory import anonymous_contact_label, human_display_name

        blocks: list[str] = []
        for card in cards:
            name = human_display_name(
                card.display_name,
                user_id=card.user_id,
                key=card.key,
            ) or anonymous_contact_label(card.channel)
            if include_routing_id and card.user_id:
                header = f"## {name} [user_id: {card.user_id}] [person: {card.key}]"
            else:
                header = f"## {name}"
            if card.body.strip():
                blocks.append(f"{header}\n{card.body.strip()}")
        return Entries(blocks, "\n\n")

    # ------------------------------------------------------------------
    # Notebook (topic-addressed projection over the diary)
    # ------------------------------------------------------------------

    async def get_notebook_context(self, current_text: str = "") -> str:
        """Render the notebook index for prompt injection.

        Deliberately an index, not the notebook: key-recalled notes carry a
        title and one snippet line so the model can decide whether to open
        them with ``read_memory``.
        """
        query = str(current_text or "").strip()
        if not query:
            return ""

        try:
            from ..context.audience import active_scope
            scope = active_scope.get()
            if scope is None:
                recalled = await self.note_store.recall(query, limit=AgentConfig.NOTEBOOK_RECALL_MAX)
            else:
                visible = await scope.notes(await self.note_store.snapshot())
                recalled = visible.recall(query, limit=AgentConfig.NOTEBOOK_RECALL_MAX)
        except Exception as exc:
            logger.warning("Failed to read notebook: %s", exc, exc_info=True)
            return ""

        return self._render_notebook_index(recalled)

    @classmethod
    def _render_notebook_index(cls, notes: List["Note"]) -> str:
        """Keep title and snippet together through final prompt budgeting."""
        return Entries(cls._format_notebook_row(note) for note in notes)

    @staticmethod
    def _format_notebook_row(note: "Note") -> str:
        header = f"- (notes:{note.id}) {note.title}"
        text = " ".join((note.body or "").split())
        if not text:
            return header
        limit = AgentConfig.NOTEBOOK_SNIPPET_MAX_CHARS
        if len(text) > limit:
            text = text[:limit].rstrip() + "..."
        return f"{header}\n  {text}"

    async def _prepare_journal_entry(
        self,
        messages: List[dict],
        target_date: date,
        existing_content: str,
    ) -> Optional[str]:
        """Generate a slice without writing any part of its cursor window.

        An empty slice means the service explicitly accepted a no-entry result:
        do not append, but still commit its cursor. Model failure returns None,
        leaving both diary and cursor untouched.
        """
        try:
            earlier = await self._earlier_diary_entry(messages, target_date)
            content = await self.llm_service.format_diary_entry(
                messages=messages,
                journal_date=target_date.isoformat(),
                existing_today=self._existing_diary_context(existing_content),
                **({"earlier_entry": earlier} if earlier else {}),
            )
            return content.strip()
        except Exception as exc:
            self._last_maintenance["error"] = str(exc)
            logger.error("Diary slice generation failed: %s", exc)
        return None

    async def _earlier_diary_entry(self, messages: List[dict], target_date: date) -> str:
        """Recall one recent incident by quotes, technical names, or shared topic terms."""
        from ..memory_projection import _extract_search_terms

        text = " ".join(str(m.get("content") or "") for m in messages if not m.get("already_journaled"))
        quotes = re.findall(r'[「“"]([^「」“”"\n]{4,80})[」”"]', text)
        names = re.findall(r"\b[a-zA-Z][a-zA-Z0-9]*(?:[-_.][a-zA-Z0-9]+)+\b", text)
        high_signal = {term.casefold() for term in (*quotes, *names)}
        topic_terms = {term.casefold() for term in _extract_search_terms(text)} - high_signal
        if not high_signal and not topic_terms:
            return ""
        best, best_score = "", 0
        for days_back in range(1, 8):
            path = self.memory.daily_path(target_date - timedelta(days=days_back))
            for entry in reversed(self._split_diary_entries(await self.memory.read_file(path))):
                excerpt = self._diary_excerpt(entry)
                folded = excerpt.casefold()
                score = (
                    sum(len(term) * 2 for term in high_signal if term in folded)
                    + sum(len(term) for term in topic_terms if term in folded)
                )
                if score > best_score:
                    best, best_score = excerpt, score
        return best if best_score >= 4 else ""

    @staticmethod
    def _diary_excerpt(entry: str) -> str:
        """Keep the setup and outcome of verbose legacy entries for continuity."""
        return entry if len(entry) <= 600 else entry[:300] + "\n…\n" + entry[-297:]

    def _existing_diary_context(self, text: str) -> str:
        """Trim original and staged slices with the same prompt budget."""
        if not text.strip():
            return ""
        entries = self._split_diary_entries(text)
        if not entries:
            return ""
        excerpts = [self._diary_excerpt(entry) for entry in entries]
        trimmed = self._trim_recent_diary_entries(excerpts, self.EXISTING_TODAY_MAX_CHARS)
        # Drop the prompt-budget notice; the writer should see diary prose only.
        if trimmed.startswith(self.DIARY_OMITTED_NOTICE):
            trimmed = trimmed[len(self.DIARY_OMITTED_NOTICE):].lstrip("\n")
        return trimmed.strip()

    def _split_records_for_source_budget(self, records: List[dict]) -> List[List[dict]]:
        batches: list[list[dict]] = []
        current_batch: list[dict] = []
        current_chars = 0

        for record in records:
            estimated_chars = self._estimate_record_chars(record)
            if current_batch and current_chars + estimated_chars > self.max_journal_source_chars:
                batches.append(current_batch)
                current_batch = [record]
                current_chars = estimated_chars
                continue
            current_batch.append(record)
            current_chars += estimated_chars

        if current_batch:
            batches.append(current_batch)
        return batches

    @staticmethod
    def _estimate_record_chars(record: dict) -> int:
        # Estimate: content length + header overhead (~120 chars for speaker/timestamp markers).
        return len(str(record.get("content", ""))) + 120

    # ------------------------------------------------------------------
    # Daily consolidation (merge completed day's slices into one entry)
    # ------------------------------------------------------------------

    async def consolidate_completed_dailies(
        self,
        today: Optional[date] = None,
    ) -> int:
        """Consolidate completed multi-slice or verbose daily pages within the lookback window.

        Archives raw multi-slice files under ``memory/.daily_raw/`` before
        atomically replacing the daily page via CAS. Manual edits to an already
        consolidated page are never overwritten.
        """
        if not AgentConfig.DIARY_CONSOLIDATION_ENABLED:
            return 0
        if not callable(getattr(self.llm_service, "consolidate_daily_diary", None)):
            return 0

        current_day = today or date.today()
        lookback = max(1, int(AgentConfig.DIARY_CONSOLIDATION_LOOKBACK_DAYS))
        consolidated_count = 0
        async with self._maintenance_guard():
            healthy, _ = await self._recover_pending_commit_locked()
            if not healthy:
                return 0
            for days_back in range(lookback, 0, -1):
                target_date = current_day - timedelta(days=days_back)
                if await self._consolidate_single_day_locked(target_date):
                    consolidated_count += 1
        return consolidated_count

    async def _consolidate_single_day_locked(self, target_date: date) -> bool:
        daily_path = self.memory.daily_path(target_date)
        old_bytes = await asyncio.to_thread(read_bytes, daily_path)
        if not old_bytes:
            return False

        raw_text = old_bytes.decode("utf-8", errors="replace").strip()
        if not raw_text:
            return False

        date_key = target_date.isoformat()
        state = await asyncio.to_thread(self._load_consolidation_state_sync)
        if date_key in state:
            # Already consolidated (or manually edited afterward): leave untouched.
            return False

        entries = self._split_diary_entries(raw_text)
        min_chars = max(1, int(AgentConfig.DIARY_CONSOLIDATION_MIN_CHARS))
        if len(entries) < 2 and len(raw_text) <= min_chars:
            return False

        if await self._has_pending_messages_for_date(target_date):
            return False

        consolidated = await self._consolidate_source_bounded(raw_text, date_key)
        if not consolidated:
            return False

        heading = f"## {date_key}"
        new_bytes = f"\n{heading}\n\n{consolidated.rstrip()}\n".encode("utf-8")

        raw_archive_path = self._daily_raw_path(target_date)
        try:
            async with self.memory._write_lock:
                if not raw_archive_path.exists():
                    await finish_write(
                        asyncio.to_thread(atomic_write_bytes, raw_archive_path, old_bytes),
                        logger=logger,
                    )
                await finish_write(
                    asyncio.to_thread(
                        atomic_write_bytes,
                        daily_path,
                        new_bytes,
                        expected=old_bytes,
                    ),
                    logger=logger,
                )
        except JournalConflictError:
            logger.warning("Skipping daily consolidation for %s: file changed concurrently", date_key)
            return False

        state[date_key] = {
            "raw_sha256": digest(old_bytes),
            "consolidated_sha256": digest(new_bytes),
            "raw_entries": len(entries),
            "raw_chars": len(raw_text),
            "consolidated_chars": len(consolidated),
            "consolidated_at": datetime.now().astimezone().isoformat(),
        }
        await finish_write(
            asyncio.to_thread(self._save_consolidation_state_sync, state),
            logger=logger,
        )
        logger.info(
            "Consolidated daily diary %s: %d slices, %d → %d chars",
            date_key, len(entries), len(raw_text), len(consolidated),
        )
        return True

    async def _consolidate_source_bounded(self, raw_text: str, date_key: str) -> str:
        max_chars = max(4000, int(AgentConfig.DIARY_SUMMARY_SOURCE_MAX_CHARS))
        if len(raw_text) <= max_chars:
            return (await self.llm_service.consolidate_daily_diary(raw_text, date_key)).strip()

        chunks = self._chunk_sections(self._split_diary_entries(raw_text), max_chars, separator="\n\n")
        partials: list[str] = []
        for chunk in chunks:
            part = (await self.llm_service.consolidate_daily_diary(chunk, date_key)).strip()
            if part:
                partials.append(part)
        if not partials:
            return ""
        if len(partials) == 1:
            return partials[0]
        return (await self.llm_service.consolidate_daily_diary("\n\n".join(partials), date_key)).strip()

    async def _has_pending_messages_for_date(self, target_date: date) -> bool:
        latest_cursor = await self.message_storage.get_latest_message_cursor()
        if latest_cursor <= self._last_processed_message_id:
            return False
        probe_end = min(latest_cursor, self._last_processed_message_id + max(16, self.diary_write_batch))
        pending = await self.message_storage.get_messages_in_cursor_range(
            start_exclusive=self._last_processed_message_id,
            end_inclusive=probe_end,
        )
        for message in pending:
            dt = self._local_datetime(message.timestamp)
            if dt is not None and dt.date() <= target_date:
                return True
        return False

    def _daily_raw_path(self, target_date: date) -> Path:
        return (
            self.memory.root
            / ".daily_raw"
            / str(target_date.year)
            / f"{target_date.year}-{target_date.month:02d}"
            / f"{target_date.isoformat()}.md"
        )

    def _consolidation_state_path(self) -> Path:
        return self.memory.root / ".daily_consolidated.json"

    def _load_consolidation_state_sync(self) -> dict:
        raw = read_bytes(self._consolidation_state_path())
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _save_consolidation_state_sync(self, state: dict) -> None:
        payload = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(self._consolidation_state_path(), payload)

    # ------------------------------------------------------------------
    # Summary auto-generation
    # ------------------------------------------------------------------

    async def generate_previous_weekly_summary_if_missing(
        self,
        today: Optional[date] = None,
    ) -> bool:
        """Generate the previous completed week's summary if it is missing."""
        async with self._maintenance_guard():
            current_day = today or date.today()
            last_week_day = current_day - timedelta(days=7)
            week_start, week_end = self.memory.week_range_for(last_week_day)
            if week_end >= current_day:
                return False

            weekly_path = self.memory.weekly_path(week_start, week_end)
            if weekly_path.exists():
                return False

            return await self._generate_weekly(week_start, week_end)

    async def generate_previous_monthly_summary_if_missing(
        self,
        today: Optional[date] = None,
    ) -> bool:
        """Generate the previous completed month's summary if it is missing."""
        async with self._maintenance_guard():
            last_year, last_month = self._previous_month(today or date.today())
            monthly_path = self.memory.monthly_path(last_year, last_month)
            if monthly_path.exists():
                return False
            return await self._generate_monthly(last_year, last_month)

    async def generate_previous_yearly_summary_if_missing(
        self,
        today: Optional[date] = None,
    ) -> bool:
        """Generate the previous completed year's summary if it is missing."""
        async with self._maintenance_guard():
            target_year = (today or date.today()).year - 1
            yearly_path = self.memory.yearly_path(target_year)
            if yearly_path.exists():
                return False
            return await self._generate_yearly(target_year)

    @staticmethod
    def _previous_month(current_day: date) -> tuple[int, int]:
        if current_day.month == 1:
            return current_day.year - 1, 12
        return current_day.year, current_day.month - 1

    async def _generate_weekly(self, week_start: date, week_end: date) -> bool:
        sections: list[str] = []
        current = week_start
        while current <= week_end:
            text = (await self.memory.read_file(self.memory.daily_path(current))).strip()
            if text:
                sections.append(f"[daily {current.isoformat()}]\n{text}")
            current += timedelta(days=1)
        return await self._write_summary_sections(
            sections, "weekly", f"{week_start.isoformat()} to {week_end.isoformat()}",
            self.memory.weekly_path(week_start, week_end),
        )

    async def _generate_monthly(self, year: int, month: int) -> bool:
        """Build a monthly summary from in-month weekly summaries plus uncovered edge days."""
        import calendar

        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
        covered_days: set[date] = set()
        dated_sections: list[tuple[date, str]] = []

        cursor = first
        seen_weeks: set[tuple[date, date]] = set()
        while cursor <= last:
            w_start, w_end = self.memory.week_range_for(cursor)
            if (w_start, w_end) not in seen_weeks:
                seen_weeks.add((w_start, w_end))
                if w_start >= first and w_end <= last:
                    text = (await self.memory.read_file(self.memory.weekly_path(w_start, w_end))).strip()
                    if text:
                        dated_sections.append((
                            w_start,
                            f"[weekly {w_start.isoformat()} to {w_end.isoformat()}]\n{text}",
                        ))
                        day = w_start
                        while day <= w_end:
                            covered_days.add(day)
                            day += timedelta(days=1)
            cursor += timedelta(days=1)

        day = first
        while day <= last:
            if day not in covered_days:
                text = (await self.memory.read_file(self.memory.daily_path(day))).strip()
                if text:
                    dated_sections.append((day, f"[daily {day.isoformat()}]\n{text}"))
            day += timedelta(days=1)

        dated_sections.sort(key=lambda item: item[0])
        sections = [section for _, section in dated_sections]
        return await self._write_summary_sections(
            sections, "monthly", f"{year}-{month:02d}", self.memory.monthly_path(year, month),
        )

    async def _generate_yearly(self, year: int) -> bool:
        sections: list[str] = []
        for month in range(1, 13):
            text = (await self.memory.read_file(self.memory.monthly_path(year, month))).strip()
            if text:
                sections.append(f"# {year}-{month:02d}\n\n{text}")
        return await self._write_summary_sections(
            sections, "yearly", str(year), self.memory.yearly_path(year),
        )

    async def _write_summary_sections(
        self,
        sections: list[str],
        period: str,
        label: str,
        path: Path,
    ) -> bool:
        if not sections:
            return False
        separator = "\n\n" if period == "yearly" else "\n---\n"
        max_chars = max(4000, int(AgentConfig.DIARY_SUMMARY_SOURCE_MAX_CHARS))
        combined = separator.join(sections)
        if len(combined) <= max_chars:
            return await self._write_summary(combined, period, label, path)

        chunks = self._chunk_sections(sections, max_chars, separator=separator)
        partials: list[str] = []
        for idx, chunk in enumerate(chunks, 1):
            partial = await self.llm_service.generate_summary(
                chunk, period, f"{label} (part {idx}/{len(chunks)})",
            )
            if partial:
                partials.append(partial)
        if not partials:
            return False
        if len(partials) == 1:
            await self.memory.write_summary(path, partials[0])
            logger.info("Generated %s summary: %s", period, label)
            return True
        return await self._write_summary("\n\n".join(partials), period, label, path)

    @staticmethod
    def _chunk_sections(sections: list[str], max_chars: int, *, separator: str = "\n\n") -> list[str]:
        chunks: list[str] = []
        current: list[str] = []
        current_len = 0
        sep_len = len(separator)
        for section in sections:
            piece = section.strip()
            if not piece:
                continue
            if len(piece) > max_chars:
                if current:
                    chunks.append(separator.join(current))
                    current, current_len = [], 0
                for start in range(0, len(piece), max_chars):
                    chunks.append(piece[start:start + max_chars])
                continue
            added = len(piece) + (sep_len if current else 0)
            if current and current_len + added > max_chars:
                chunks.append(separator.join(current))
                current, current_len = [piece], len(piece)
            else:
                current.append(piece)
                current_len += added
        if current:
            chunks.append(separator.join(current))
        return chunks

    async def _write_summary(self, source: str, period: str, label: str, path: Path) -> bool:
        if not source.strip():
            return False
        summary = await self.llm_service.generate_summary(source, period, label)
        if not summary:
            return False
        await self.memory.write_summary(path, summary)
        logger.info("Generated %s summary: %s", period, label)
        return True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def request_maintenance(self, *, today: Optional[date] = None) -> asyncio.Task:
        """Coalesce message and heartbeat wakeups into one finite worker."""
        self._maintenance_requested = True
        if today is not None:
            for due, generate in (
                (AgentConfig.DIARY_CONSOLIDATION_ENABLED, self.consolidate_completed_dailies),
                (today.weekday() == 0, self.generate_previous_weekly_summary_if_missing),
                (today.day == 1, self.generate_previous_monthly_summary_if_missing),
                (today.month == 1 and today.day == 1, self.generate_previous_yearly_summary_if_missing),
            ):
                if due:
                    self._pending_summaries[generate] = today
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = asyncio.create_task(
                self._maintenance_worker(), name="xagent-memory-maintenance")
        return self._maintenance_task

    async def _maintenance_worker(self) -> None:
        try:
            while self._maintenance_requested:
                self._maintenance_requested = False
                summaries, self._pending_summaries = self._pending_summaries, {}
                if await self.run_maintenance():
                    self._maintenance_requested = True
                for generate, today in summaries.items():
                    try:
                        await generate(today=today)
                    except Exception:
                        logger.warning("Periodic memory summary failed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Background memory maintenance failed", exc_info=True)

    async def cancel_maintenance(self) -> None:
        """Stop background work before final shutdown/restart maintenance."""
        self._maintenance_requested = False
        self._pending_summaries.clear()
        task = self._maintenance_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._maintenance_task = None

    async def recover_pending_commit(self) -> bool:
        """Recover operational diary state after the host acquires ownership.

        Return False when a window needs review or disk recovery failed. No
        model calls are made, and ordinary maintenance runs this same recovery
        before deciding whether a new source window is eligible.
        """
        async with self._maintenance_guard():
            healthy, _ = await self._recover_pending_commit_locked()
            return healthy

    async def get_maintenance_status(self) -> dict:
        """Report operational backlog and review state without blocking a write."""
        latest_cursor = await self.message_storage.get_latest_message_cursor()
        receipt = None
        error = self._receipt_error
        try:
            receipt = await asyncio.to_thread(self._journal_commits.load)
            error = None
        except (ValueError, OSError, KeyError, TypeError) as exc:
            error = str(exc)
        needs_review = []
        if self._cursor_error:
            needs_review.append({"reason": self._cursor_error, "cursor_path": str(self._state_path())})
        if error:
            needs_review.append({"reason": error, "receipt_path": str(self._journal_commits.path)})
        elif receipt and receipt["status"] == "needs_review":
            needs_review.append({
                "commit_id": receipt["commit_id"],
                "target_date": receipt["target_date"],
                "start_exclusive": receipt["start_exclusive"],
                "end_inclusive": receipt["end_inclusive"],
                "reason": receipt.get("reason", "Diary commit needs review"),
            })
        last = dict(self._last_maintenance)
        if not last and receipt:
            last = {
                "status": receipt["status"], "commit_id": receipt["commit_id"],
                "finished_at": receipt.get("completed_at"),
            }
        projection = {}
        try:
            state = await asyncio.to_thread(self.projector._load)
            cursor = state["cursor"] or 0
            deferred = state.get("deferred", [])
            staged_cursor = (state["pending"] or {}).get("cursor", cursor)
            waiting = sum(r["end"] == staged_cursor and r["retry_at"] is not None for r in deferred)
            if deferred:
                last.pop("projection_error", None)  # Draft details stay local to the operator.
            projection = {
                "retry_waiting": waiting,
                "review_batches": len(deferred) - waiting,
                "cursor": cursor,
                "backlog": max(0, self._last_processed_message_id - cursor),
                "pending_write": state["pending"] is not None,
            }
        except (ValueError, OSError) as exc:
            projection["error"] = str(exc)
        return {
            "cursor": self._last_processed_message_id,
            "projection": projection,
            "latest_cursor": latest_cursor,
            "backlog": max(0, latest_cursor - self._last_processed_message_id),
            "pending_commit": bool(receipt and receipt["status"] == "prepared"),
            "needs_review": needs_review,
            "last_maintenance": last,
        }

    async def _recover_pending_commit_locked(self) -> tuple[bool, bool]:
        try:
            receipt = await asyncio.to_thread(self._journal_commits.load)
            self._receipt_error = None
            try:
                cursor = await asyncio.to_thread(self._read_state_sync)
                if cursor < self._verified_cursor:
                    raise ValueError("Journal cursor moved backwards")
                if receipt and receipt["status"] == "completed" and cursor != receipt["end_inclusive"]:
                    raise ValueError("Journal cursor disagrees with completed commit")
                required = max(cursor, receipt["end_inclusive"] if receipt else 0)
                if required and required > await self.message_storage.get_latest_message_cursor():
                    raise ValueError("Journal cursor or commit exceeds available message history")
            except (ValueError, OSError) as exc:
                self._cursor_error = str(exc)
                self._last_maintenance.update(status="needs_review", error=str(exc))
                return False, False
            if self._cursor_error and self._last_maintenance.get("error") == self._cursor_error:
                self._last_maintenance.pop("error")
                self._last_maintenance["status"] = "recovered"
            self._cursor_error = None
            if not receipt or receipt["status"] == "completed":
                self._last_processed_message_id = self._verified_cursor = cursor
                return True, False
            # Expose only verified progress while this window is unresolved.
            self._last_processed_message_id = self._verified_cursor = min(cursor, receipt["cursor_before"])
            if receipt["status"] == "needs_review":
                self._last_maintenance["status"] = "needs_review"
                return False, False
            recovered = await finish_write(self._apply_prepared_receipt(receipt, cursor=cursor), logger=logger)
            return recovered, recovered
        except Exception as exc:
            self._receipt_error = str(exc)
            self._last_maintenance.update(status="failed", error=str(exc))
            logger.error("Diary commit recovery failed: %s", exc, exc_info=True)
            return False, False

    async def _prepare_and_commit_window(
        self, target_date: date, old_content: bytes, prepared_content: str,
        start_exclusive: int, end_inclusive: int,
    ) -> bool:
        async def commit() -> bool:
            receipt = await asyncio.to_thread(
                self._journal_commits.prepare,
                target_date=target_date, old_content=old_content,
                prepared_content=prepared_content,
                cursor_before=self._last_processed_message_id,
                start_exclusive=start_exclusive, end_inclusive=end_inclusive,
            )
            return await self._apply_prepared_receipt(receipt)

        try:
            return await finish_write(commit(), logger=logger)
        except Exception as exc:
            self._last_maintenance.update(status="failed", error=str(exc))
            logger.error("Failed to commit diary window: %s", exc, exc_info=True)
            return False

    async def _apply_prepared_receipt(self, receipt: dict, *, cursor: int | None = None) -> bool:
        # This entire routine is shielded, including cursor and final receipt.
        # Keep the store's lock until all its worker-thread writes finish.
        async with self.memory._write_lock:
            if cursor is None:
                cursor = self._last_processed_message_id
            if cursor == receipt["end_inclusive"]:
                if not await asyncio.to_thread(self._journal_commits.verify_applied, receipt):
                    self._last_maintenance["status"] = "needs_review"
                    return False
                await asyncio.to_thread(self._journal_commits.complete, receipt)
                self._last_processed_message_id = self._verified_cursor = cursor
                self._last_maintenance.pop("error", None)
                self._last_maintenance.update(status="completed", commit_id=receipt["commit_id"])
                return True
            if cursor != receipt["cursor_before"]:
                receipt.update(status="needs_review", reason="Journal cursor changed outside this commit")
                await asyncio.to_thread(self._journal_commits.save, receipt)
                self._last_maintenance["status"] = "needs_review"
                return False
            if not await asyncio.to_thread(self._journal_commits.apply, receipt):
                self._last_maintenance["status"] = "needs_review"
                logger.error("Diary commit %s needs review: %s", receipt["commit_id"], receipt.get("reason"))
                return False
            if not await self._commit_processed_message_id(receipt["end_inclusive"]):
                self._last_maintenance["status"] = "failed"
                return False
            await asyncio.to_thread(self._journal_commits.complete, receipt)
            self._last_maintenance.pop("error", None)
            self._last_maintenance.update(status="completed", commit_id=receipt["commit_id"])
            logger.info(
                "Journal commit %s persisted cursor %d→%d",
                receipt["commit_id"], receipt["cursor_before"], receipt["end_inclusive"],
            )
            return True

    @asynccontextmanager
    async def _maintenance_guard(self):
        async with self._maintenance_lock:
            async with hold_file_lock(self._acquire_process_lock_sync):
                yield

    async def _commit_processed_message_id(self, processed_message_id: int) -> bool:
        normalized_id = self._non_negative_int(processed_message_id, 0)
        try:
            await asyncio.to_thread(self._write_state_sync, normalized_id)
        except Exception as exc:
            logger.error("Failed to persist journal state: %s", exc)
            return False
        self._last_processed_message_id = self._verified_cursor = normalized_id
        return True

    def _read_state_sync(self) -> int:
        path = self._state_path()
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError("Invalid journal cursor, expected a non-negative integer")
        cursor = int(raw)
        if cursor > 2**63 - 1:
            raise ValueError("Journal cursor exceeds SQLite integer range")
        return cursor

    def _journal_cursor_file_exists(self) -> bool:
        return self._state_path().is_file()

    def _diary_has_historical_days(self) -> bool:
        """True when durable daily files exist for a day other than today."""
        daily_root = self.memory.root / "daily"
        if not daily_root.exists():
            return False
        today = date.today().isoformat()
        for path in daily_root.rglob("*.md"):
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            if path.stem != today:
                return True
        return False

    async def _bootstrap_missing_journal_cursor_locked(self) -> bool:
        """Adopt the latest message cursor when copied memory lacks journal state.

        Copying ``messages/`` + ``memory/`` without ``.journal_cursor`` used to
        look like an empty checkpoint and trigger a full message rebuild into
        today's diary. Seed forward only when durable memory looks established:
        historical daily files, or projection files plus a backlog large enough
        that maintenance would otherwise auto-drain.
        """
        if self._journal_cursor_file_exists():
            return False
        if self._last_processed_message_id != 0:
            return False
        latest_message_id = await self.message_storage.get_latest_message_cursor()
        if latest_message_id <= 0:
            return False
        historical = self._diary_has_historical_days()
        projected = self.projector.projection_files_exist()
        if not historical and not (
            projected and latest_message_id >= self.diary_write_batch
        ):
            return False
        logger.warning(
            "Journal cursor missing while established memory exists; "
            "seeding cursor to %d without rebuilding from messages",
            latest_message_id,
        )
        if not await self._commit_processed_message_id(latest_message_id):
            raise OSError("Failed to bootstrap journal cursor")
        self._last_maintenance["bootstrapped_cursor"] = latest_message_id
        return True

    def _write_state_sync(self, cursor: int) -> None:
        atomic_write_bytes(self._state_path(), str(int(cursor)).encode("utf-8"))

    def _acquire_process_lock_sync(self, cancelled: threading.Event):
        return acquire_file_lock(self.memory.root / ".journal_maintenance.lock", cancelled)

    def _state_path(self) -> Path:
        return self.memory.root / ".journal_cursor"

    @staticmethod
    def _positive_int(value: Optional[int], default: int) -> int:
        if value is None:
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    @staticmethod
    def _non_negative_int(value: Optional[int], default: int) -> int:
        if value is None:
            return int(default)
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return int(default)
        return parsed if parsed >= 0 else int(default)
