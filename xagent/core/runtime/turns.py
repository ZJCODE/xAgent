"""Operational turn receipts; raw messages and diary remain the memory sources."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path

from ...schemas import Message
from ...utils.file_lock import drain_task, finish_write
from ..inbox import scoped_event_key

logger = logging.getLogger(__name__)


# Keep the three-column table compatible with older writers. SQLite maintains
# this covering index on every write, including imports and legacy updates.
_STATE = """CASE WHEN json_valid(record_json) THEN
    coalesce(json_extract(record_json, '$.state'), 'invalid') ELSE 'invalid' END"""
_REVIEW = """CASE WHEN json_valid(record_json) THEN
    (json_extract(record_json, '$.state') IS NULL OR coalesce(json_extract(record_json, '$.needs_review'), 0))
    ELSE 1 END"""


class _InvalidSteer(ValueError):
    """Safe diagnostic without the original message or metadata."""


class TurnStore:
    def __init__(self, path: Path | None = None, *,
                 store_steer: Callable[[dict, dict], Awaitable[Message]] | None = None):
        self._store_steer = store_steer
        self._pending_steers: dict[str, dict] = {}
        self.path = path
        self._records: dict[str, dict] = {}
        self._steers: dict[str, dict] = {}
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("""CREATE TABLE IF NOT EXISTS turns (
                    turn_id TEXT PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
                    record_json TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS steer_receipts (
                    event_key TEXT PRIMARY KEY, ack_json TEXT NOT NULL
                )""")
                # Only uncommitted history needs a work item. Legacy receipts
                # remain readable and are never inferred to be unprocessed.
                connection.execute("""CREATE TABLE IF NOT EXISTS pending_steers (
                    event_key TEXT PRIMARY KEY, turn_id TEXT NOT NULL, metadata_json TEXT NOT NULL
                )""")
                connection.execute("CREATE INDEX IF NOT EXISTS pending_by_turn ON pending_steers(turn_id)")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    async def begin(self, *, event_key: str, turn_id: str | None = None, legacy_key: str | None = None,
                    legacy_confirmed: bool = False, **metadata) -> tuple[dict, bool]:
        claim = asyncio.create_task(asyncio.to_thread(
            self._begin, event_key, turn_id, metadata, legacy_key, legacy_confirmed,
        ))
        try:
            return await asyncio.shield(claim)
        except asyncio.CancelledError:
            record, fresh = await drain_task(claim)
            if fresh:
                await self.finish_admission(record)
            raise

    @staticmethod
    def _resume_unstarted(record, incoming):
        # Only new durable inbox claims have explicit proof that no execution
        # started. Older interrupted records, including legacy DMs, stay closed.
        if (incoming.get("channel") != "weixin" or record.get("channel") != "weixin"
                or incoming.get("execution_started") is not False
                or record.get("execution_started") is not False
                or record.get("state") != "interrupted"
                or record.get("side_effect_started") or record.get("events")):
            return False
        record.update(state="accepting", needs_review=False, updated_at=time.time())
        return True

    def _begin(self, event_key, turn_id, metadata, legacy_key=None, legacy_confirmed=False):
        record = {
            **metadata, "event_key": event_key, "turn_id": turn_id or uuid.uuid4().hex,
            "state": "accepting", "created_at": time.time(), "updated_at": time.time(),
            "events": [],
        }
        if self.path is None:
            ack = self._steers.get(event_key)
            if ack:
                parent = next((r for r in self._records.values() if r["turn_id"] == ack["turn_id"]), {})
                return self.steer_receipt(ack, parent.get("state")), False
            existing = self._records.get(event_key)
            if existing is not None:
                if self._resume_unstarted(existing, record):
                    return dict(existing, resumed=True), True
                return dict(existing), False
            if turn_id and any(row["turn_id"] == turn_id for row in self._records.values()):
                record["turn_id"] = uuid.uuid4().hex
            self._records[event_key] = record
            return dict(record), True
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT record_json FROM turns WHERE event_key=?", (event_key,)).fetchone()
            if row:
                existing = json.loads(row[0])
                if self._resume_unstarted(existing, record):
                    connection.execute("UPDATE turns SET record_json=? WHERE event_key=?", (
                        json.dumps(existing, ensure_ascii=False), event_key,
                    ))
                    return dict(existing, resumed=True), True
                return existing, False
            pending = connection.execute("""
                SELECT p.turn_id, CAST(s.ack_json AS BLOB), CAST(p.metadata_json AS BLOB)
                FROM pending_steers p LEFT JOIN steer_receipts s USING(event_key)
                WHERE p.event_key=?
            """, (event_key,)).fetchone()
            if pending:
                try:
                    ack, _ = self._decode_pending(event_key, *pending)
                except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    # Never turn an orphaned receipt into a new model request.
                    record.update(turn_id=pending[0], state="interrupted", needs_review=True)
                    return record, False
            else:
                row = connection.execute("SELECT ack_json FROM steer_receipts WHERE event_key=?", (event_key,)).fetchone()
                ack = json.loads(row[0]) if row else None
            if ack is not None:
                parent = connection.execute(
                    f"SELECT {_STATE} FROM turns WHERE turn_id=?", (ack["turn_id"],),
                ).fetchone()
                return self.steer_receipt(ack, parent[0] if parent else None), False
            if legacy_key:
                # Legacy DMs lacked a bot account. Only an account-specific reply
                # receipt can authorize resuming their delivery after an upgrade.
                old = connection.execute("SELECT record_json FROM turns WHERE event_key=?", (legacy_key,)).fetchone()
                if old and legacy_confirmed:
                    return json.loads(old[0]), False
                if old or connection.execute("SELECT 1 FROM steer_receipts WHERE event_key=?", (legacy_key,)).fetchone():
                    record.pop("execution_started", None)
                    record.update(state="interrupted", needs_review=True, reason="Unattributed legacy event")
            if turn_id and connection.execute("SELECT 1 FROM turns WHERE turn_id=?", (turn_id,)).fetchone():
                record["turn_id"] = uuid.uuid4().hex
            connection.execute("INSERT INTO turns VALUES(?,?,?)", (
                record["turn_id"], event_key, json.dumps(record, ensure_ascii=False),
            ))
        return record, record["state"] == "accepting"

    @staticmethod
    def steer_receipt(ack, parent_state=None):
        ids = {key: ack[key] for key in ("turn_id", "event_id", "request_id")}
        if parent_state in {"interrupted", "failed", "timeout", "cancelled"}:
            event = {"type": "duplicate", **ids, "state": parent_state, "needs_review": True}
            return {**ids, "state": parent_state, "events": [event, {"type": "done", **ids}]}
        return {**ids, "state": "steered", "events": [ack, {"type": "done", **ids, "steered": True}]}

    async def finish_admission(self, record: dict, *, steer: dict | None = None,
                               metadata: dict | None = None) -> None:
        """Replace a provisional claim with a steer receipt, or release a rejected claim."""
        if record.get("resumed") and not steer:
            # Cancellation or queue rejection must preserve the original turn
            # ID, which may already be attached to an idempotent history write.
            await self.update(record["turn_id"], state="interrupted", needs_review=True)
            return

        def finish():
            key = record["event_key"]
            if self.path is None:
                if steer:
                    self._steers[key] = steer
                    self._pending_steers[key] = dict(metadata or {})
                del self._records[key]
                return
            with self._connect() as connection:
                if steer:
                    connection.execute("INSERT INTO steer_receipts(event_key, ack_json) VALUES(?,?)",
                                       (key, json.dumps(steer, ensure_ascii=False)))
                    connection.execute("INSERT INTO pending_steers VALUES(?,?,?)",
                                       (key, steer["turn_id"], json.dumps(metadata, ensure_ascii=False)))
                connection.execute("DELETE FROM turns WHERE event_key=? AND turn_id=?", (key, record["turn_id"]))
        await finish_write(asyncio.to_thread(finish))

    async def commit_steer_history(self, key: str, ack: dict, metadata: dict) -> Message:
        """Remove work only after the idempotent message write has committed."""
        if self._store_steer is None:
            raise RuntimeError("Steer history storage is unavailable")

        async def commit():
            message = await self._store_steer(ack, metadata)
            await asyncio.to_thread(remove)
            return message

        def remove():
            if self.path is None:
                self._pending_steers.pop(key, None)
                return
            with self._connect() as connection:
                connection.execute("DELETE FROM pending_steers WHERE event_key=?", (key,))
        return await finish_write(commit())

    @staticmethod
    def _decode_pending(key, turn_id, raw_ack, raw_meta):
        if raw_ack is None:
            raise _InvalidSteer("Missing steer receipt")
        ack, meta = json.loads(raw_ack), json.loads(raw_meta)
        if not isinstance(ack, dict) or not isinstance(meta, dict):
            raise _InvalidSteer("Invalid steer payload")
        if (ack["type"] != "steered" or meta["steer"] is not True
                or not isinstance(ack["content"], str) or not ack["content"].strip()
                or not isinstance(meta["steer_received_at"], (int, float))
                or not math.isfinite(meta["steer_received_at"])
                or any(ack[k] is not None and not isinstance(ack[k], str)
                       for k in ("channel", "user_id", "room_name"))):
            raise _InvalidSteer("Invalid steer fields")
        ids = ("turn_id", "event_id", "request_id")
        if ack["turn_id"] != turn_id or any(not isinstance(ack[k], str) or not ack[k] or ack[k] != meta[k] for k in ids):
            raise _InvalidSteer("Mismatched steer identifiers")
        scope = [ack["channel"] or "local", ack["user_id"], ack["room_name"]]
        if ack["channel"] == "weixin" and meta.get("account_id"):
            scope.append(meta["account_id"])
        if json.loads(meta["event_scope"]) != scope or scoped_event_key(meta) != key:
            raise _InvalidSteer("Mismatched steer scope")
        return ack, meta

    def _read_pending(self, db, turn_id=None):
        rows = db.execute("""
            SELECT p.event_key, p.turn_id, CAST(s.ack_json AS BLOB), CAST(p.metadata_json AS BLOB)
            FROM pending_steers p LEFT JOIN steer_receipts s USING(event_key)
            WHERE (? IS NULL OR p.turn_id=?) ORDER BY p.rowid
        """, (turn_id, turn_id))
        for key, parent, raw_ack, raw_meta in rows:
            try:
                ack, meta = self._decode_pending(key, parent, raw_ack, raw_meta)
            except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
                # Preserve both raw rows for repair. Do not log message content.
                reason = str(exc) if isinstance(exc, _InvalidSteer) else type(exc).__name__
                yield key, None, None, {"event_key": key, "turn_id": parent, "reason": reason}
            else:
                yield key, ack, meta, None

    def _pending(self, turn_id: str | None):
        if self.path is None:
            return [(key, self._steers[key], meta) for key, meta in self._pending_steers.items()
                    if turn_id is None or self._steers[key]["turn_id"] == turn_id]
        ready = []
        with self._connect() as connection:
            for key, ack, meta, issue in self._read_pending(connection, turn_id):
                if issue:
                    logger.warning("Steer needs review key=%s cause=%s", key, issue["reason"])
                else:
                    ready.append((key, ack, meta))
        return ready

    async def restore_pending(self, turn_id: str | None = None) -> None:
        """Repair history only. Never replay model calls, tools or delivery."""
        if self._store_steer is None:
            return
        for key, ack, metadata in await asyncio.to_thread(self._pending, turn_id):
            try:
                await self.commit_steer_history(key, ack, metadata)
            except Exception as exc:
                # Leave the durable item for the next recovery. A single failed
                # history write must not prevent startup or hide cancellation.
                logger.warning("Steer history deferred turn_id=%s cause=%s", ack["turn_id"], type(exc).__name__)

    async def update(self, turn_id: str, **changes) -> None:
        await finish_write(asyncio.to_thread(self._update, turn_id, changes))

    def _update(self, turn_id, changes):
        if self.path is None:
            for record in self._records.values():
                if record["turn_id"] == turn_id:
                    record.update(changes, updated_at=time.time())
                    return
            if changes.get("execution_started"):
                raise RuntimeError("Missing inbound turn claim")
            return
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT record_json FROM turns WHERE turn_id=?", (turn_id,)).fetchone()
            if row is None:
                if changes.get("execution_started"):
                    raise RuntimeError("Missing inbound turn claim")
                return
            record = json.loads(row[0])
            record.update(changes, updated_at=time.time())
            connection.execute("UPDATE turns SET record_json=? WHERE turn_id=?", (
                json.dumps(record, ensure_ascii=False), turn_id,
            ))

    async def recover(self) -> int:
        """Never replay work after a crash; its external effects are unknown."""
        if self.path is None:
            recovered = 0
            for record in await self.list_records():
                if record["state"] in {"accepting", "accepted", "running"}:
                    await self.update(record["turn_id"], state="interrupted", needs_review=True)
                    recovered += 1
        else:
            recovered = await finish_write(asyncio.to_thread(self._recover_disk))
        await self.restore_pending()
        return recovered

    async def list_records(self) -> list[dict]:
        return await asyncio.to_thread(self._list_records)

    def _list_records(self):
        if self.path is None:
            return [dict(record) for record in self._records.values()]
        with self._connect() as connection:
            return [json.loads(row[0]) for row in connection.execute("SELECT record_json FROM turns")]

    @staticmethod
    def _ensure_index(db):
        # First-time upgrade can read a large legacy database. Run off-loop.
        db.execute(f"CREATE INDEX IF NOT EXISTS turns_by_state ON turns(({_STATE}), ({_REVIEW}))")

    def _recover_disk(self):
        with self._connect() as db:
            self._ensure_index(db)
            return db.execute(f"""
                UPDATE turns INDEXED BY turns_by_state
                SET record_json=json_set(record_json, '$.state', 'interrupted',
                    '$.needs_review', json('true'), '$.updated_at', ?)
                WHERE ({_STATE}) IN ('accepting', 'accepted', 'running')
            """, (time.time(),)).rowcount

    def _disk_status(self):
        with self._connect() as db:
            self._ensure_index(db)
            rows = db.execute(f"""
                SELECT ({_STATE}), count(*), sum({_REVIEW})
                FROM turns INDEXED BY turns_by_state GROUP BY ({_STATE})
            """).fetchall()
            pending = damaged = 0
            issues = []
            for _, _, _, issue in self._read_pending(db):
                pending += 1
                if issue:
                    damaged += 1
                    if len(issues) < 20:
                        issues.append(issue)
            return {
                "states": {state: count for state, count, _ in rows},
                "needs_review": sum(review for _, _, review in rows) + damaged,
                "pending_steers": pending,
                **({"steer_issues": issues, "damaged_steers": damaged} if issues else {}),
            }

    async def get_status(self) -> dict:
        if self.path is not None:
            return await asyncio.to_thread(self._disk_status)
        records = await self.list_records()
        states: dict[str, int] = {}
        for record in records:
            states[record["state"]] = states.get(record["state"], 0) + 1
        return {
            "states": states,
            "needs_review": sum(bool(row.get("needs_review")) for row in records),
            "pending_steers": len(self._pending_steers),
        }
