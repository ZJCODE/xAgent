"""Disk-backed state for the Weixin iLink adapter."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any, Optional

from ...core.journal_commits import atomic_write_bytes
from ...core.runtime.task_receipts import DeliveryRejectedError, DeliveryUncertainError
from ...utils.file_lock import acquire_file_lock, finish_write, hold_file_lock, release_file_lock


@dataclass(frozen=True)
class WeixinCredentials:
    token: str
    base_url: str
    account_id: str
    user_id: str
    saved_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WeixinCredentials":
        token = str(data.get("token") or data.get("bot_token") or "").strip()
        base_url = str(data.get("base_url") or data.get("baseUrl") or "").strip().rstrip("/")
        account_id = str(data.get("account_id") or data.get("accountId") or data.get("ilink_bot_id") or "").strip()
        user_id = str(data.get("user_id") or data.get("userId") or data.get("ilink_user_id") or "").strip()
        saved_at = str(data.get("saved_at") or data.get("savedAt") or "").strip()
        if not token or not base_url or not account_id or not user_id:
            raise ValueError("Invalid Weixin credential payload")
        return cls(token=token, base_url=base_url, account_id=account_id, user_id=user_id, saved_at=saved_at)


class ReplyReceipt:
    """Per-DM delivery log. The file lock allows only one outstanding send."""

    def __init__(self, directory: Path, account_id: str, user_id: str, message_id: str, text_limit: int):
        identity = json.dumps([account_id, user_id, message_id], ensure_ascii=False).encode()
        digest = hashlib.sha256(identity).hexdigest()
        self.path = directory / digest[:2] / (digest + ".json")
        # A bounded set of OS locks also covers overlapping adapter lifetimes.
        self.lock_path = self.path.parent / "delivery.lock"
        self.parts: set[str] = set()
        self.sending: str | None = None
        self.text_limit = text_limit

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return {}

    async def _refresh(self) -> None:
        data = await asyncio.to_thread(self._load)
        self.parts = set(data.get("parts", ()))
        self.text_limit = data.get("text_limit", self.text_limit)
        self.sending = data.get("sending")

    async def completed(self) -> bool:
        await self._refresh()
        if self.sending:
            # A concurrent sender may still be saving the acknowledgement.
            async with self.locked():
                return "done" in self.parts
        return "done" in self.parts

    @asynccontextmanager
    async def locked(self):
        async with hold_file_lock(partial(acquire_file_lock, self.lock_path)):
            await self._refresh()
            if self.sending:
                raise DeliveryUncertainError("Previous Weixin reply part has no acknowledgement")
            yield self

    def confirmed(self, part: str) -> bool:
        return "done" in self.parts or part in self.parts

    async def _save(self, parts: set[str], sending: str | None = None) -> None:
        data = {"parts": sorted(parts)}
        if "done" not in parts:
            data["text_limit"] = self.text_limit
        if sending:
            data["sending"] = sending
        await finish_write(asyncio.to_thread(atomic_write_bytes, self.path, json.dumps(data).encode()))
        self.parts, self.sending = parts, sending

    @asynccontextmanager
    async def sending_part(self, part: str):
        # The caller holds locked() through the entire transport operation.
        # Cancellation, lost responses and failed confirm writes all leave
        # the intent on disk. Only definite rejection permits another send.
        await self._save(self.parts, sending=part)
        try:
            yield
        except DeliveryRejectedError:
            await self._save(self.parts)
            raise
        else:
            await self.confirm(part)

    async def confirm(self, part: str) -> None:
        if not self.confirmed(part):
            await self._save({"done"} if part == "done" else self.parts | {part})


class WeixinStateStore:
    """State files rooted inside an xAgent runtime directory."""

    def __init__(self, runtime_dir: str | Path, *, create: bool = True) -> None:
        self.runtime_dir = Path(runtime_dir).expanduser().resolve()
        self.root = self.runtime_dir / "weixin"
        self.accounts_dir = self.root / "accounts"
        if create:
            self.accounts_dir.mkdir(parents=True, exist_ok=True)

    def credential_path(self, account_id: str) -> Path:
        return self.accounts_dir / f"{_safe_account_id(account_id)}.json"

    def sync_path(self, account_id: str) -> Path:
        return self.accounts_dir / f"{_safe_account_id(account_id)}.sync.json"

    def context_path(self, account_id: str) -> Path:
        return self.accounts_dir / f"{_safe_account_id(account_id)}.context-tokens.json"

    def save_credentials(self, credentials: WeixinCredentials) -> None:
        saved_at = credentials.saved_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        payload = {**asdict(credentials), "saved_at": saved_at}
        _atomic_write_json(self.credential_path(credentials.account_id), payload, mode=0o600)

    def load_credentials(self, account_id: str) -> Optional[WeixinCredentials]:
        payload = _load_json(self.credential_path(account_id))
        if not isinstance(payload, dict):
            return None
        try:
            return WeixinCredentials.from_dict(payload)
        except ValueError:
            return None

    def delete_credentials(self, account_id: str) -> None:
        _unlink_if_exists(self.credential_path(account_id))

    def _read_sync(self, account_id: str) -> dict:
        try:
            state = json.loads(self.sync_path(account_id).read_bytes())
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict) or state.get("account_id", account_id) != account_id:
            raise ValueError("Invalid Weixin account checkpoint")
        # Old checkpoints contained just get_updates_buf.
        state.setdefault("account_id", account_id)
        state.setdefault("pending", {})
        state.setdefault("recent", [])
        if not isinstance(state["pending"], dict) or not isinstance(state["recent"], list):
            raise ValueError("Invalid Weixin pending inbox")
        return state

    @contextmanager
    def _edit_sync(self, account_id: str):
        path = self.sync_path(account_id)
        lock = acquire_file_lock(path.with_suffix(".lock"))
        try:
            state = self._read_sync(account_id)
            yield state
            atomic_write_bytes(path, json.dumps(state, ensure_ascii=False).encode())
        finally:
            release_file_lock(lock)

    def checkpoint(self, account_id: str) -> tuple[str, dict[str, dict]]:
        state = self._read_sync(account_id)
        return str(state.get("get_updates_buf") or ""), state["pending"]

    def load_sync_buf(self, account_id: str) -> str:
        return self.checkpoint(account_id)[0]

    def save_sync_buf(self, account_id: str, sync_buf: str) -> None:
        with self._edit_sync(account_id) as state:
            state["get_updates_buf"] = sync_buf

    def clear_sync_buf(self, account_id: str) -> None:
        # Session renewal must not discard work already accepted for this account.
        self.save_sync_buf(account_id, "")

    def stage_page(self, account_id: str, previous: str, cursor: str, messages: dict[str, dict]) -> dict:
        """Commit the whole page before permitting the next long poll."""
        with self._edit_sync(account_id) as state:
            if str(state.get("get_updates_buf") or "") != previous:
                raise RuntimeError("Weixin cursor changed during poll")
            pending = state["pending"]
            ready = {}
            for key, message in messages.items():
                if key not in state["recent"]:
                    saved = pending.setdefault(key, message)
                    saved["context_token"] = message["context_token"]
                    ready[key] = saved
            state["get_updates_buf"] = cursor
        return ready

    def acknowledge(self, account_id: str, key: str) -> None:
        with self._edit_sync(account_id) as state:
            if state["pending"].pop(key, None) is not None:
                # Retain only digests for quick rejection of recent redeliveries.
                state["recent"] = [*state["recent"][-511:], key]

    def load_context_tokens(self, account_id: str) -> dict[str, str]:
        payload = _load_json(self.context_path(account_id))
        if not isinstance(payload, dict):
            return {}
        tokens: dict[str, str] = {}
        for user_id, token in payload.items():
            user_text = str(user_id or "").strip()
            token_text = str(token or "").strip()
            if user_text and token_text:
                tokens[user_text] = token_text
        return tokens

    def save_context_tokens(self, account_id: str, tokens: dict[str, str]) -> None:
        payload = {str(user): str(token) for user, token in tokens.items() if str(user) and str(token)}
        _atomic_write_json(self.context_path(account_id), payload, mode=0o600)

    def clear_context_tokens(self, account_id: str) -> None:
        _unlink_if_exists(self.context_path(account_id))


def _safe_account_id(account_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_", ".", "@"} else "_" for ch in str(account_id)) or "default"


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        tmp_path.chmod(mode)
    except OSError:
        pass
    tmp_path.replace(path)
    try:
        path.chmod(mode)
    except OSError:
        pass


def _unlink_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return
