"""Local host process for the built-in browser web client and device gateway."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import os
import signal
import threading
import webbrowser
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import uvicorn
from fastapi import FastAPI

from ..cli.agents import management_root
from ..cli.web_client import browser_address
from ..global_config import load_global_config
from ..server.admin_routes import register_admin_routes
from .agent_routes import register_agent_session_routes
from .channel_routes import register_channel_routes
from .device_gateway import create_device_gateway_app
from .gateway_routes import register_gateway_routes
from .proxy import register_api_proxy
from .session import WebAgentSession
from .spa import register_spa_routes

_STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
WEB_WS_PING_INTERVAL = 10.0
WEB_WS_PING_TIMEOUT = 10.0


class _SharedSignalServer(uvicorn.Server):
    """Uvicorn server whose shutdown is coordinated by WebClientServer."""

    @contextmanager
    def capture_signals(self):
        yield


class WebClientServer:
    """Serve the SPA, admin data for every registered agent, proxy chat/voice
    traffic for the selected agent, and optionally host the isolated Device Gateway."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        api_url: str,
        config_dir: Optional[str] = None,
        initial_agent: Optional[str] = None,
        static_dir: Optional[Path] = None,
        registry_root: Optional[Path] = None,
        device_gateway_enabled: Optional[bool] = None,
        device_gateway_host: Optional[str] = None,
        device_gateway_port: Optional[int] = None,
        trusted_proxies: Optional[Sequence[str]] = None,
        global_config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.api_url = api_url.rstrip("/")
        self.static_dir = static_dir or _STATIC_DIR
        self.registry_root = registry_root
        index_path = self.static_dir / "index.html"
        if not index_path.is_file():
            raise FileNotFoundError(
                f"Web client UI assets missing at {self.static_dir}. "
                "From source, run npm ci and npm run build in frontend/. For packaged installations, run: pip install --user --force-reinstall myxagent"
            )
        self.logger = logging.getLogger(self.__class__.__name__)

        loaded_global = dict(global_config) if isinstance(global_config, Mapping) else load_global_config(root=registry_root)
        gw_cfg = loaded_global.get("device_gateway") if isinstance(loaded_global.get("device_gateway"), Mapping) else {}
        public_cfg = loaded_global.get("public") if isinstance(loaded_global.get("public"), Mapping) else {}

        self.global_config = loaded_global
        self.public_web_url = str(public_cfg.get("web_url") or "").strip()
        self.public_device_url = str(public_cfg.get("device_url") or "").strip()
        raw_proxies = trusted_proxies if trusted_proxies is not None else public_cfg.get("trusted_proxies") or ("127.0.0.1", "::1")
        self.trusted_proxies = [str(item).strip() for item in raw_proxies if str(item).strip()]

        self.device_gateway_enabled = (
            bool(device_gateway_enabled)
            if device_gateway_enabled is not None
            else bool(gw_cfg.get("enabled", True))
        )
        self.device_gateway_host = str(device_gateway_host or gw_cfg.get("host") or "127.0.0.1")
        self.device_gateway_port = int(device_gateway_port if device_gateway_port is not None else gw_cfg.get("port", 1416))

        self.session = WebAgentSession(
            initial_config_dir=Path(config_dir).expanduser().resolve() if config_dir else management_root(),
            initial_agent_name=initial_agent,
            initial_api_url=self.api_url,
            registry_root=registry_root,
        )
        self.app = self._create_app()
        self.device_app = create_device_gateway_app(
            registry_root=registry_root,
            logger=logging.getLogger(f"{self.__class__.__name__}.DeviceGateway"),
        )

    def _create_app(self) -> FastAPI:
        app = FastAPI(
            title="xAgent Web Client",
            description="Browser client for the xAgent api channel",
            version="1.0.0",
        )

        @app.get("/api/ready", include_in_schema=False)
        async def readiness():
            # Startup must not wait for Agent status, storage, or an upstream API.
            return {
                "web": True,
                "pid": os.getpid(),
                "device_gateway": self.device_gateway_enabled,
            }

        register_agent_session_routes(app, self.session)
        register_channel_routes(app, self.session)
        register_gateway_routes(
            app,
            registry_root=self.registry_root,
            device_gateway_enabled=self.device_gateway_enabled,
            device_gateway_host=self.device_gateway_host,
            device_gateway_port=self.device_gateway_port,
            on_device_url_changed=self._set_public_device_url,
        )
        register_admin_routes(
            app,
            self.session.get_current_admin,
            on_config_written=self.session.invalidate_admin_cache,
        )
        register_api_proxy(
            app,
            resolve_api_url=self.session.get_current_api_url,
            resolve_local_api_url=self.session.get_current_local_api_url,
            resolve_runtime_root=self.session.get_current_runtime_root,
            logger=self.logger,
        )
        register_spa_routes(app, static_dir=self.static_dir, logger=self.logger)
        return app

    def _set_public_device_url(self, value: str) -> None:
        self.public_device_url = value

    def _uvicorn_config(self, app: FastAPI, *, host: str, port: int) -> uvicorn.Config:
        return uvicorn.Config(
            app,
            host=host,
            port=port,
            ws_ping_interval=WEB_WS_PING_INTERVAL,
            ws_ping_timeout=WEB_WS_PING_TIMEOUT,
            proxy_headers=True,
            forwarded_allow_ips=self.trusted_proxies or ["127.0.0.1", "::1"],
            timeout_graceful_shutdown=5,
        )

    def _build_servers(self) -> list[_SharedSignalServer]:
        servers = [_SharedSignalServer(self._uvicorn_config(self.app, host=self.host, port=self.port))]
        if self.device_gateway_enabled:
            if self.device_gateway_host == self.host and self.device_gateway_port == self.port:
                raise ValueError(
                    f"Device gateway cannot share the web client address ({self.host}:{self.port}). "
                    "Configure a distinct device_gateway.port in ~/.xagent/config.yaml."
                )
            servers.append(
                _SharedSignalServer(
                    self._uvicorn_config(
                        self.device_app,
                        host=self.device_gateway_host,
                        port=self.device_gateway_port,
                    )
                )
            )
        return servers

    async def _serve_all(self) -> None:
        servers = self._build_servers()
        loop = asyncio.get_running_loop()

        def _request_shutdown() -> None:
            for server in servers:
                server.should_exit = True

        registered_signals: list[signal.Signals] = []
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, _request_shutdown)
                registered_signals.append(sig)
            except NotImplementedError:  # pragma: no cover - Windows fallback
                pass

        tasks = [asyncio.create_task(server.serve()) for server in servers]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            _request_shutdown()
            if pending:
                await asyncio.wait(pending)
            for task in tasks:
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for sig in registered_signals:
                try:
                    loop.remove_signal_handler(sig)
                except NotImplementedError:  # pragma: no cover
                    pass

    def run(self, *, open_browser: bool = False) -> None:
        self.logger.info("Starting xAgent Web Client on %s:%s", self.host, self.port)
        self.logger.info("Proxying to api channel at %s", self.api_url)
        if self.device_gateway_enabled:
            self.logger.info(
                "Starting xAgent Device Gateway on %s:%s",
                self.device_gateway_host,
                self.device_gateway_port,
            )

        if open_browser:
            url = self.public_web_url or f"http://{browser_address(self.host, self.port)}"
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()

        asyncio.run(self._serve_all())
