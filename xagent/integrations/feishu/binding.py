"""Feishu application registration and per-Agent credential storage."""
from __future__ import annotations

import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


def validate_app_id(app_id: str) -> str:
    if not isinstance(app_id, str) or not re.fullmatch(r"cli_[A-Za-z0-9_-]{1,128}", app_id):
        raise ValueError("Invalid Feishu App ID")
    return app_id


def secret_path(root: Path, app_id: str) -> Path:
    return root / "feishu" / "accounts" / validate_app_id(app_id)


def save_binding(root: Path, selection) -> dict:
    app_id = selection.get("app_id")
    path = secret_path(root, app_id)
    secret = selection.get("app_secret")
    if not isinstance(secret, str) or not secret.strip():
        raise ValueError("Missing Feishu App Secret")
    brand = selection.get("brand", "feishu")
    if brand not in ("feishu", "lark"):
        raise ValueError("Unrecognized Feishu domain")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as handle:
        tmp = Path(handle.name)
        try:
            handle.write(secret.strip())
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return {"app_id": app_id, "brand": brand}


async def register(name, on_qr_code):
    from lark_oapi import aregister_app

    result = await aregister_app(
        on_qr_code=on_qr_code, source="xagent", app_preset={"name": name},
        addons={
            "preset": False,
            "scopes": {"tenant": ["im:message.p2p_msg:readonly", "im:message.group_at_msg:readonly",
                                  "im:message:send_as_bot", "im:chat:read"]},
            "events": {"items": {"tenant": ["im.message.receive_v1"]}},
        },
    )
    brand = (result.get("user_info") or {}).get("tenant_brand", "feishu")
    return {"app_id": result["client_id"], "app_secret": result["client_secret"],
            "brand": "lark" if brand == "lark" else "feishu"}


class GroupSettings:
    def __init__(self, root: Path, app_id: str):
        self.directory = root / "feishu" / "groups" / validate_app_id(app_id)

    def _path(self, chat_id: str) -> Path:
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,128}", chat_id):
            raise ValueError("Expected a Feishu group chat ID starting with oc_")
        return self.directory / chat_id

    def generation(self, chat_id: str) -> int:
        try:
            return self._path(chat_id).stat().st_mtime_ns
        except FileNotFoundError:
            return 0

    def set_enabled(self, chat_id: str, enabled: bool):
        path = self._path(chat_id)
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        else:
            path.unlink(missing_ok=True)
