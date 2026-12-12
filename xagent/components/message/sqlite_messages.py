"""SQLite-backed message-history storage."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Union

from ...core.config import AgentConfig
from ...schemas import Message, RoleType
from ...utils.search_terms import normalize_terms, score_text


MessageBatch = Union[Message, Sequence[Message]]


class IncompatibleMessageSchemaError(RuntimeError):
    """Raised when an existing messages table cannot be used without data loss."""


class MessageStorageConfig:
    """Configuration constants for ``MessageStorage``."""

    DEFAULT_MESSAGE_COUNT = 100
    CONNECT_TIMEOUT = 5.0
    TABLE_NAME = "messages"
    CURRENT_COLUMNS = {"id", "timestamp", "message_json"}
    DEFAULT_SEARCH_MAX_RESULTS = 20
    DEFAULT_SEARCH_MAX_CHARS = 6000
    SEARCH_FETCH_LIMIT_CAP = 150


def _message_with_storage_cursor(message: Message, cursor: int) -> Message:
    """Return a copy of *message* tagged with its SQLite row id."""
    metadata = dict(message.metadata or {})
    metadata[AgentConfig.MESSAGE_STORAGE_CURSOR_KEY] = int(cursor)
    return message.model_copy(update={"metadata": metadata})


class MessageStorage:
    """Persistent message storage for one ordered stream, backed by SQLite."""

    def __init__(self, path: str) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(self.__class__.__name__)
        self._recall_lock = threading.Lock()
        self._index_task = None
        self._index_enabled = False
        self._index_pending = False
        self._recall_path = self.path.absolute().with_name(self.path.name + ".recall.db")
        self._initialize_database()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            str(self.path),
            timeout=MessageStorageConfig.CONNECT_TIMEOUT,
        )
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize_database(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            columns = {
                row["name"]
                for row in connection.execute(
                    f"PRAGMA table_info({MessageStorageConfig.TABLE_NAME})"
                ).fetchall()
            }

            if not columns:
                self._create_current_schema(connection)
            elif MessageStorageConfig.CURRENT_COLUMNS.issubset(columns):
                self._ensure_current_indexes(connection)
            else:
                raise IncompatibleMessageSchemaError(
                    f"Refusing to open messages store at {self.path}: "
                    f"table {MessageStorageConfig.TABLE_NAME!r} has columns {sorted(columns)}, "
                    f"expected at least {sorted(MessageStorageConfig.CURRENT_COLUMNS)}. "
                    "The existing table was left untouched."
                )

            connection.commit()

    def _create_current_schema(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {MessageStorageConfig.TABLE_NAME} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                message_json TEXT NOT NULL
            )
            """
        )
        self._ensure_current_indexes(connection)

    def _ensure_current_indexes(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            f"""
            CREATE INDEX IF NOT EXISTS idx_{MessageStorageConfig.TABLE_NAME}_id
            ON {MessageStorageConfig.TABLE_NAME} (id)
            """
        )

        connection.execute("""CREATE INDEX IF NOT EXISTS idx_messages_event ON messages(
            json_extract(message_json, '$.metadata.event_id'), json_extract(message_json, '$.metadata.event_scope'))""")
        connection.execute("""CREATE INDEX IF NOT EXISTS idx_messages_delivery ON messages(
            json_extract(message_json, '$.metadata.delivery_key'))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS proactive_receipts (
            recipient TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
            PRIMARY KEY(recipient, source))""")
        # Visible to the operator, separate from the Agent's global memory stream.
        connection.execute("""CREATE TABLE IF NOT EXISTS room_history (
            event_key TEXT NOT NULL UNIQUE, timestamp REAL NOT NULL, message_json TEXT NOT NULL)""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_room_history_time ON room_history(timestamp)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_messages_time ON messages(timestamp)")

        connection.execute("""CREATE INDEX IF NOT EXISTS idx_room_history_assistant_time
            ON room_history(timestamp) WHERE json_extract(message_json,'$.role')='assistant'""")
        connection.execute("""CREATE INDEX IF NOT EXISTS idx_private_history
            ON messages(json_extract(message_json,'$.channel'), json_extract(message_json,'$.sender_id'), timestamp)
            WHERE json_extract(message_json,'$.role')='user'
            AND json_extract(message_json,'$.room_name') IS NULL""")

        connection.execute("""CREATE INDEX IF NOT EXISTS idx_mixed_input ON messages(id)
            WHERE json_extract(message_json,'$.role')='user' AND (
              json_extract(message_json,'$.room_name') IS NOT NULL OR
              json_extract(message_json,'$.channel') IS NULL OR
              json_extract(message_json,'$.sender_id') IS NULL OR
              json_extract(message_json,'$.metadata.memory_policy')='never')""")

    async def record_room_message(self, key: str, message: Message) -> None:
        if not message.room_name:
            raise ValueError("Room history requires a room")
        await asyncio.to_thread(self._record_room_message_sync, key, message)

    def _record_room_message_sync(self, key, message):
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO room_history(event_key,timestamp,message_json) VALUES (?,?,?)",
                (key, message.timestamp, message.model_dump_json()),
            )

    async def recent_private_history(self, current: Message, archive_namespace: str,
                                     event_namespace: str, limit: int) -> List[Message]:
        """Read the speaker's direct and shared turns alongside ordinary Agent experience."""
        def read():
            with self._connect() as connection:
                rows = connection.execute("""
                    WITH shared AS (
                        SELECT u.rowid AS incoming, a.rowid AS reply
                        FROM room_history a JOIN room_history u
                          ON u.event_key = :archive || json_extract(a.message_json,'$.metadata.source_message_id')
                        WHERE instr(a.event_key, :archive) = 1
                          AND json_extract(a.message_json,'$.role') = 'assistant'
                          AND json_extract(u.message_json,'$.role') = 'user'
                          AND json_extract(u.message_json,'$.sender_id') = :speaker
                          AND json_extract(u.message_json,'$.channel') = :channel
                          AND json_extract(a.message_json,'$.channel') = :channel
                          AND json_extract(a.message_json,'$.room_name') = json_extract(u.message_json,'$.room_name')
                          AND a.timestamp <= :at
                        ORDER BY a.timestamp DESC, a.rowid DESC LIMIT :limit
                    )
                    SELECT id, timestamp, message_json, id AS sequence FROM messages m
                    WHERE timestamp <= :at AND (
                        json_extract(message_json,'$.channel') IS NOT :channel
                        OR json_extract(message_json,'$.type') != 'message'
                        OR (json_extract(message_json,'$.room_name') IS NULL
                            AND json_extract(message_json,'$.metadata.event_id') IS NULL
                            AND json_extract(message_json,'$.recipient_id') = :speaker)
                        OR (instr(json_extract(message_json,'$.metadata.event_id'), :events) = 1 AND EXISTS (
                            SELECT 1 FROM messages u
                            WHERE json_extract(u.message_json,'$.metadata.event_id') = json_extract(m.message_json,'$.metadata.event_id')
                              AND json_extract(u.message_json,'$.role') = 'user'
                              AND json_extract(u.message_json,'$.channel') = :channel
                              AND json_extract(u.message_json,'$.room_name') IS json_extract(m.message_json,'$.room_name')
                              AND json_extract(u.message_json,'$.sender_id') = :speaker
                        ))
                    )
                    UNION ALL
                    SELECT -rowid AS id, timestamp, message_json, rowid AS sequence FROM room_history
                    WHERE rowid IN (SELECT incoming FROM shared UNION SELECT reply FROM shared)
                      AND timestamp <= :at
                    ORDER BY timestamp DESC, sequence DESC, id DESC LIMIT :limit
                """, dict(archive=archive_namespace + ":", events=event_namespace + ":",
                          channel=current.channel, speaker=current.sender_id, at=current.timestamp, limit=limit))
                return self._messages_from_rows(reversed(rows.fetchall()))
        return await asyncio.to_thread(read)

    async def recent_room_conversation(self, channel, archive_namespace, event_namespace, room, limit, *, room_display_name=""):
        """Resume the recent conversation for this channel binding and room."""
        def read():
            with self._connect() as connection:
                rows = connection.execute("""
                    SELECT timestamp, message_json FROM room_history
                    WHERE instr(event_key, ?) = 1 AND json_extract(message_json,'$.channel') = ?
                      AND json_extract(message_json,'$.room_name') = ?
                    UNION ALL
                    SELECT timestamp, message_json FROM messages
                    WHERE instr(json_extract(message_json,'$.metadata.event_id'), ?) = 1
                      AND json_extract(message_json,'$.room_name') = ?
                      AND json_extract(message_json,'$.channel') = ?
                      AND json_extract(message_json,'$.type') = 'message'
                    ORDER BY timestamp DESC LIMIT ?
                """, (archive_namespace + ":", channel, room,
                      event_namespace + ":", room, channel, limit)).fetchall()
                messages = [Message.model_validate_json(row["message_json"]) for row in reversed(rows)]
                if room_display_name and any(not m.metadata.get("room_display_name") for m in messages):
                    # Older records have the routing ID alone. Fill only missing display metadata
                    # for the same binding and room, preserving any titles recorded before a rename.
                    for table, key, namespace in (
                        ("room_history", "event_key", archive_namespace),
                        ("messages", "json_extract(message_json,'$.metadata.event_id')", event_namespace),
                    ):
                        connection.execute(f"""
                            UPDATE {table} SET message_json = json_set(message_json, '$.metadata.room_display_name', ?)
                            WHERE instr({key}, ?) = 1 AND json_extract(message_json,'$.channel') = ?
                              AND json_extract(message_json,'$.room_name') = ?
                              AND coalesce(json_extract(message_json,'$.metadata.room_display_name'), '') = ''
                        """, (room_display_name, namespace + ":", channel, room))
                    for message in messages:
                        if not message.metadata.get("room_display_name"):
                            message.metadata["room_display_name"] = room_display_name
            return messages
        return await asyncio.to_thread(read)

    def reserve_proactive_send(self, recipient: str, source: str) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                "INSERT OR IGNORE INTO proactive_receipts VALUES (?, ?, 'sending')", (recipient, source))
            return result.rowcount == 1

    def finish_proactive_send(self, recipient: str, source: str, status: str) -> None:
        with self._connect() as connection:
            if status == "rejected":
                connection.execute("DELETE FROM proactive_receipts WHERE recipient=? AND source=?", (recipient, source))
            else:
                connection.execute("UPDATE proactive_receipts SET status=? WHERE recipient=? AND source=?",
                                   (status, recipient, source))

    def list_proactive_receipts(self, sources: Sequence[str]) -> Dict[str, List[str]]:
        keys = [str(item).strip() for item in sources if str(item).strip()]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        query = (
            f"SELECT source, recipient FROM proactive_receipts "
            f"WHERE source IN ({placeholders}) AND status != 'rejected' "
            f"ORDER BY rowid ASC"
        )
        grouped: Dict[str, List[str]] = {}
        with self._connect() as connection:
            for row in connection.execute(query, keys):
                grouped.setdefault(str(row["source"]), []).append(str(row["recipient"]))
        return grouped

    async def add_messages(
        self,
        messages: MessageBatch,
    ) -> List[Message]:
        normalized_messages = self.normalize_messages(messages)
        if not normalized_messages:
            return []
        stored = await asyncio.to_thread(self._add_messages_sync, normalized_messages)
        if self._index_enabled:
            self.start_indexing()
        return stored

    def _add_messages_sync(self, messages: List[Message]) -> List[Message]:
        stored: List[Message] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for message in messages:
                metadata = message.metadata or {}
                if metadata.get("event_id") and metadata.get("event_scope") and message.role in {RoleType.USER, RoleType.ENVIRONMENT}:
                    existing = connection.execute(
                        "SELECT id, message_json FROM messages "
                        "WHERE json_extract(message_json, '$.metadata.event_id')=? "
                        "AND json_extract(message_json, '$.metadata.event_scope')=? LIMIT 1",
                        (metadata["event_id"], metadata["event_scope"]),
                    ).fetchone()
                    if existing is not None:
                        stored.append(_message_with_storage_cursor(
                            Message.model_validate_json(existing["message_json"]), int(existing["id"]),
                        ))
                        continue
                if metadata.get("delivery_key"):
                    existing = connection.execute(
                        "SELECT id, message_json FROM messages WHERE "
                        "json_extract(message_json, '$.metadata.delivery_key')=? LIMIT 1",
                        (metadata["delivery_key"],),
                    ).fetchone()
                    if existing is not None:
                        stored.append(_message_with_storage_cursor(Message.model_validate_json(existing["message_json"]), int(existing["id"])))
                        continue
                cursor = connection.execute(
                    f"""
                    INSERT INTO {MessageStorageConfig.TABLE_NAME} (timestamp, message_json)
                    VALUES (?, ?)
                    """,
                    (message.timestamp, message.model_dump_json()),
                ).lastrowid
                stored.append(_message_with_storage_cursor(message, int(cursor)))
            connection.commit()
        return stored

    async def add_message_once(self, message: Message, *, idempotency_key: str) -> Message:
        metadata = {**(message.metadata or {}), "delivery_key": idempotency_key}
        stored = await self.add_messages(message.model_copy(update={"metadata": metadata}))
        return stored[0]

    async def get_message_by_metadata(self, key: str, value, *, role=None) -> Optional[Message]:
        """Find a persisted receipt reference without depending on prompt windows."""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("Invalid metadata key")
        return await asyncio.to_thread(self._get_message_by_metadata_sync, key, value, role)

    def _get_message_by_metadata_sync(self, key, value, role):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, message_json FROM messages WHERE "
                f"json_extract(message_json, '$.metadata.{key}')=? ORDER BY id DESC",
                (value,),
            )
            for row in rows:
                message = Message.model_validate_json(row["message_json"])
                if role is None or message.role == role or message.role.value == role:
                    return _message_with_storage_cursor(message, int(row["id"]))
        return None

    async def get_messages(
        self,
        count: int = MessageStorageConfig.DEFAULT_MESSAGE_COUNT,
        offset: int = 0,
    ) -> List[Message]:
        count, offset = self.validate_pagination(count, offset)
        return await asyncio.to_thread(self._get_history_sync, count, offset)

    def _get_history_sync(self, count: int, offset: int) -> List[Message]:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT id, message_json, timestamp FROM messages
                UNION ALL
                SELECT -rowid AS id, message_json, timestamp FROM room_history
                ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?
            """, (count, offset)).fetchall()
        return self._messages_from_rows(reversed(rows))

    async def get_recent_experience(self, count: int) -> List[Message]:
        return await asyncio.to_thread(self._get_messages_sync, count)

    def _get_messages_sync(self, count: int, offset: int = 0) -> List[Message]:
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, message_json
                FROM {MessageStorageConfig.TABLE_NAME}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (count, offset),
            ).fetchall()

        return self._messages_from_rows(reversed(rows))

    async def patch_latest_assistant_metadata(
        self,
        *,
        channel: str,
        recipient_id: str,
        metadata: dict,
    ) -> bool:
        return await asyncio.to_thread(
            self._patch_latest_assistant_metadata_sync,
            channel,
            recipient_id,
            metadata,
        )

    def _patch_latest_assistant_metadata_sync(
        self,
        channel: str,
        recipient_id: str,
        metadata: dict,
    ) -> bool:
        if not metadata:
            return False
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, message_json
                FROM {MessageStorageConfig.TABLE_NAME}
                ORDER BY id DESC
                LIMIT 30
                """
            ).fetchall()
            for row in rows:
                try:
                    message = Message.model_validate_json(row["message_json"])
                except Exception:
                    continue
                if message.role != RoleType.ASSISTANT:
                    continue
                if channel and message.channel != channel:
                    continue
                if recipient_id and message.recipient_id not in {None, recipient_id}:
                    continue
                merged = dict(message.metadata or {})
                merged.update(metadata)
                message = message.model_copy(update={"metadata": merged})
                connection.execute(
                    f"""
                    UPDATE {MessageStorageConfig.TABLE_NAME}
                    SET message_json = ?
                    WHERE id = ?
                    """,
                    (message.model_dump_json(), int(row["id"])),
                )
                connection.commit()
                return True
        return False

    async def clear_messages(self) -> None:
        await asyncio.to_thread(self._clear_messages_sync)

    def _clear_messages_sync(self) -> None:
        with self._connect() as connection:
            connection.execute(f"DELETE FROM {MessageStorageConfig.TABLE_NAME}")
            connection.execute("DELETE FROM proactive_receipts")
            connection.execute("DELETE FROM room_history")
            connection.commit()

        with self._recall_lock:
            if self._recall_path.exists():
                try:
                    with closing(sqlite3.connect(self._recall_path, timeout=.1)) as cache, cache:
                        cache.execute("DELETE FROM evidence")
                        cache.execute("DELETE FROM progress")
                except sqlite3.Error:
                    self.logger.warning("Could not clear derived recall index")

    async def get_message_count(self) -> int:
        return await asyncio.to_thread(self._get_message_count_sync)

    def _get_message_count_sync(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT (SELECT COUNT(*) FROM {MessageStorageConfig.TABLE_NAME})
                     + (SELECT COUNT(*) FROM room_history) AS message_count
                """
            ).fetchone()
        return int(row["message_count"]) if row is not None else 0

    async def get_latest_message_cursor(self) -> int:
        return await asyncio.to_thread(self._get_latest_message_cursor_sync)

    def _get_latest_message_cursor_sync(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT COALESCE(MAX(id), 0) AS latest_id
                FROM {MessageStorageConfig.TABLE_NAME}
                """
            ).fetchone()
        return int(row["latest_id"]) if row is not None else 0

    async def get_messages_in_cursor_range(
        self,
        start_exclusive: int = 0,
        end_inclusive: Optional[int] = None,
    ) -> List[Message]:
        try:
            normalized_start = max(0, int(start_exclusive))
        except (TypeError, ValueError):
            normalized_start = 0

        if end_inclusive is None:
            normalized_end = await self.get_latest_message_cursor()
        else:
            try:
                normalized_end = max(0, int(end_inclusive))
            except (TypeError, ValueError):
                normalized_end = 0

        if normalized_end <= normalized_start:
            return []

        return await asyncio.to_thread(
            self._get_messages_in_cursor_range_sync,
            normalized_start,
            normalized_end,
        )

    def _messages_from_rows(self, rows) -> List[Message]:
        messages: List[Message] = []
        for row in rows:
            try:
                message = Message.model_validate_json(row["message_json"])
            except Exception as exception:
                self.logger.warning("Skipping invalid local message: %s", exception)
                continue
            messages.append(_message_with_storage_cursor(message, int(row["id"])))
        return messages

    def _get_messages_in_cursor_range_sync(
        self,
        start_exclusive: int,
        end_inclusive: int,
    ) -> List[Message]:
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, message_json
                FROM {MessageStorageConfig.TABLE_NAME}
                WHERE id > ? AND id <= ?
                ORDER BY id ASC
                """,
                (start_exclusive, end_inclusive),
            ).fetchall()
        return self._messages_from_rows(rows)

    async def has_other_audiences(self, current):
        """Two indexed existence checks avoid scanning a long single-person history."""
        def read():
            with self._connect() as db:
                if db.execute("""SELECT 1 FROM messages
                    WHERE json_extract(message_json,'$.role')='user' AND (
                      json_extract(message_json,'$.room_name') IS NOT NULL OR
                      json_extract(message_json,'$.channel') IS NULL OR
                      json_extract(message_json,'$.sender_id') IS NULL OR
                      json_extract(message_json,'$.metadata.memory_policy')='never') LIMIT 1""").fetchone():
                    return True
                for op in ("<", ">"):
                    if db.execute(f"""
                        SELECT 1 FROM messages WHERE json_extract(message_json,'$.role')='user'
                        AND json_extract(message_json,'$.room_name') IS NULL
                        AND (json_extract(message_json,'$.channel'),json_extract(message_json,'$.sender_id'))
                            {op} (?,?) LIMIT 1
                    """, (current.channel, current.sender_id)).fetchone():
                        return True
                return False
        return await asyncio.to_thread(read)

    async def relationship_evidence(self, peers, texts):
        """Bounded candidates only. The caller must verify audience and full text."""
        from .recall_index import exact_ids

        if not peers or not texts:
            return []

        def read():
            ids = []
            if self._recall_path.exists():
                ids = exact_ids(self._recall_path, peers, texts, time.monotonic() + .04)
            with self._connect() as db:
                db.execute("PRAGMA busy_timeout=5")
                # Include recent private messages while the background index catches up.
                for peer in peers:
                    rows = db.execute("""
                        SELECT id FROM messages
                        WHERE json_extract(message_json,'$.channel')=?
                          AND json_extract(message_json,'$.sender_id')=?
                          AND json_extract(message_json,'$.role')='user'
                          AND json_extract(message_json,'$.room_name') IS NULL
                          AND timestamp < ? ORDER BY timestamp DESC LIMIT 64
                    """, (peer.channel, peer.sender_id, peer.timestamp))
                    ids.extend(row[0] for row in rows)
            return set(ids)

        return await self.evidence_by_ids(await asyncio.to_thread(read))

    async def evidence_by_ids(self, ids):
        keys = tuple(ids)
        if not keys:
            return []
        if len(keys) > 800:
            raise ValueError("Evidence batch too large")

        def read():
            with self._connect() as db:
                marks = ",".join("?" for _ in keys)
                rows = db.execute(f"SELECT id, message_json FROM messages WHERE id IN ({marks})", keys)
                return self._messages_from_rows(rows)
        return await asyncio.to_thread(read)

    def start_indexing(self):
        self._index_enabled = self._index_pending = True
        if self._index_task is None or self._index_task.done():
            self._index_task = asyncio.create_task(self._drain_index())

    async def stop_indexing(self):
        self._index_enabled = False
        if self._index_task:
            await self._index_task

    async def wait_for_index(self):
        self.start_indexing()
        await self._index_task

    async def _drain_index(self):
        try:
            while self._index_enabled and self._index_pending:
                self._index_pending = False
                if await asyncio.to_thread(self._index_batch):
                    self._index_pending = True
        except (sqlite3.Error, OSError):
            self.logger.warning("Background recall indexing failed", exc_info=True)

    def _index_batch(self):
        from .recall_index import backfill

        with self._recall_lock, self._connect() as db, closing(sqlite3.connect(self._recall_path)) as cache:
            cache.execute("PRAGMA journal_mode=WAL")
            with cache:
                cache.execute("BEGIN IMMEDIATE")
                return backfill(db, cache)

    async def recall_history(self, current: Message, terms: tuple[str, ...], period=None,
                             *, limit=12, excluded=(), deadline=None) -> List[Message]:
        return await asyncio.to_thread(self._search_evidence, current, terms, period, limit,
                                       tuple(i for i in excluded if i), deadline or time.monotonic() + .05)

    def _search_evidence(self, current, terms, period, limit, excluded, deadline):
        from .recall_index import keywords, lookup, words
        from ...core.context.sharing import same_audience

        keys = keywords(terms)
        if not keys and not period:
            return []
        lower, upper = period or (float("-inf"), float("inf"))
        with self._connect() as db:
            db.execute("PRAGMA busy_timeout=5")
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
            rows, cursor = [], 0
            if keys and self._recall_path.exists():
                try:
                    rows, cursor = lookup(db, self._recall_path, current, keys, deadline,
                                          lower, upper, limit, excluded)
                except sqlite3.Error:
                    self.logger.debug("Recall index unavailable")
            # Only inspect the unindexed tail, or a bounded date-only window.
            tail = []
            if not cursor or db.execute("SELECT 1 FROM messages WHERE id>? LIMIT 1", (cursor,)).fetchone():
                tail = db.execute("""
                    SELECT id, message_json FROM messages
                    WHERE timestamp <= ? AND timestamp >= ? AND timestamp < ? AND id > ?
                      AND json_extract(message_json,'$.channel') = ?
                      AND json_extract(message_json,'$.sender_id') = ?
                      AND json_extract(message_json,'$.role') = 'user'
                      AND json_extract(message_json,'$.room_name') IS NULL
                    ORDER BY timestamp DESC, id DESC LIMIT 128
                """, (current.timestamp, lower, upper, cursor, current.channel, current.sender_id)).fetchall()
            result = []
            for row in [*rows, *tail]:
                if time.monotonic() >= deadline or len(result) >= limit:
                    break
                if row["id"] in excluded:
                    continue
                for msg in self._messages_from_rows([row]):
                    if (same_audience(current, msg) and lower <= msg.timestamp < upper
                            and (not keys or not set(keys).isdisjoint(words(msg.content or "")))):
                        result.append(msg)
            return result

    async def search_messages(
        self,
        terms: list[str],
        date_start: Optional[str] = None,
        date_end: Optional[str] = None,
        max_results: int = MessageStorageConfig.DEFAULT_SEARCH_MAX_RESULTS,
        max_chars: int = MessageStorageConfig.DEFAULT_SEARCH_MAX_CHARS,
    ) -> str:
        """Search messages by verbatim terms using SQLite LIKE OR + hit scoring."""
        terms = normalize_terms(terms)
        if not terms:
            return ""
        max_results = max(1, int(max_results))
        max_chars = max(1, int(max_chars))
        return await asyncio.to_thread(
            self._search_messages_sync,
            terms,
            date_start,
            date_end,
            max_results,
            max_chars,
        )

    def _search_messages_sync(
        self,
        terms: list[str],
        date_start: Optional[str],
        date_end: Optional[str],
        max_results: int,
        max_chars: int,
    ) -> str:
        like_clauses = []
        params: list = []
        for term in terms:
            pattern = f"%{self._escape_like(term)}%"
            like_clauses.append(
                "("
                "json_extract(message_json, '$.content') LIKE ? ESCAPE '\\' "
                "OR json_extract(message_json, '$.sender_id') LIKE ? ESCAPE '\\' "
                "OR json_extract(message_json, '$.metadata.sender_name') LIKE ? ESCAPE '\\'"
                ")"
            )
            params.extend([pattern, pattern, pattern])
        conditions = [f"({' OR '.join(like_clauses)})"]

        if date_start:
            try:
                start_dt = datetime.strptime(date_start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                conditions.append("json_extract(message_json, '$.timestamp') >= ?")
                params.append(start_dt.timestamp())
            except (ValueError, OverflowError):
                pass

        if date_end:
            try:
                end_dt = datetime.strptime(date_end, "%Y-%m-%d").replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc
                )
                conditions.append("json_extract(message_json, '$.timestamp') <= ?")
                params.append(end_dt.timestamp())
            except (ValueError, OverflowError):
                pass

        where = " AND ".join(conditions)
        table = MessageStorageConfig.TABLE_NAME
        fetch_limit = min(max_results * 5, MessageStorageConfig.SEARCH_FETCH_LIMIT_CAP)

        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, message_json
                FROM {table}
                WHERE {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                (*params, fetch_limit),
            ).fetchall()

        if not rows:
            return ""

        scored: list[tuple[int, float, int, Message]] = []
        for row in rows:
            try:
                msg = Message.model_validate_json(row["message_json"])
            except Exception:
                continue
            hit_score = score_text(self._searchable_message_text(msg), terms)
            if hit_score <= 0:
                continue
            scored.append((hit_score, float(msg.timestamp), int(row["id"]), msg))

        scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        matched: list[str] = []
        used_chars = 0
        for _, _, _, msg in scored:
            if len(matched) >= max_results:
                break
            formatted = self._format_search_match(msg)
            separator_len = len("\n---\n") if matched else 0
            addition = separator_len + len(formatted)
            if matched and used_chars + addition > max_chars:
                break
            if not matched and len(formatted) > max_chars:
                matched.append(formatted[:max_chars])
                break
            matched.append(formatted)
            used_chars += addition

        matched.reverse()
        return "\n---\n".join(matched)

    @staticmethod
    def _escape_like(query: str) -> str:
        """Escape special LIKE wildcard characters in user query."""
        for char in ("%", "_"):
            query = query.replace(char, f"\\{char}")
        return query

    def get_stream_info(self) -> Dict[str, str]:
        return {
            "stream": "local",
            "backend": "local",
            "path": str(self.path),
        }

    def __repr__(self) -> str:
        return f"MessageStorage(path='{self.path}')"

    @staticmethod
    def normalize_messages(messages: MessageBatch) -> List[Message]:
        """Normalize caller input to a concrete list of ``Message`` objects."""
        if isinstance(messages, Message):
            return [messages]
        normalized = list(messages)
        if not all(isinstance(message, Message) for message in normalized):
            raise TypeError("messages must be a Message or a sequence of Message instances")
        return normalized

    @staticmethod
    def validate_pagination(count: int, offset: int = 0) -> tuple[int, int]:
        """Validate and normalize message pagination arguments."""
        try:
            normalized_count = int(count)
            normalized_offset = int(offset)
        except (TypeError, ValueError) as exception:
            raise ValueError("count and offset must be integers") from exception
        if normalized_count <= 0:
            raise ValueError("count must be a positive integer")
        if normalized_offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return normalized_count, normalized_offset

    @staticmethod
    def _searchable_message_text(message: Message) -> str:
        metadata = message.metadata or {}
        return "\n".join(
            part
            for part in (
                message.content or "",
                message.sender_id or "",
                str(metadata.get("sender_name") or ""),
            )
            if str(part).strip()
        )

    @staticmethod
    def _format_search_match(message: Message) -> str:
        from ...components.memory.relationship_memory import format_speaker_label

        ts = datetime.fromtimestamp(message.timestamp).strftime("%Y-%m-%d %H:%M:%S")
        sender = format_speaker_label(
            message.sender_id or "",
            str((message.metadata or {}).get("sender_name") or ""),
        ) or message.role.value
        header = f"[{ts}][speaker={sender}]"
        if message.channel:
            header += f"[channel={message.channel}]"
        if message.room_name:
            safe_room = message.room_name.replace("\n", " ").replace("]", "")
            header += f"[room={safe_room}]"
        return f"{header}\n{message.content.strip()}"
