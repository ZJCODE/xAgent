"""Admin routes for channel setup from the monitoring server."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict

from fastapi import Body, FastAPI, HTTPException

if TYPE_CHECKING:
    from .admin_service import AdminService


def register_admin_setup_routes(
    app: FastAPI,
    resolve_admin: Callable[[], "AdminService"],
    *,
    notify_config_written: Callable[[], None],
) -> None:

    @app.post("/api/channels/{channel}/setup", tags=["Setup"])
    async def owned_channel_setup(channel: str, input_data: Dict[str, Any] = Body(default_factory=dict)):
        from ..cli.setup import apply_channel_setup
        server = resolve_admin()
        try:
            result = apply_channel_setup(channel=channel, config_dir=Path(server.config_dir),
                                         selection_data=input_data.get("selection") or {},
                                         force=bool(input_data.get("force", False)))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        notify_config_written()
        return {"status": "ok", "setup": result, "needs_restart": True}
