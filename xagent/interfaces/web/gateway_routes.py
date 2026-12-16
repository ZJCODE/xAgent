"""Host-level device gateway public URL settings and readiness check routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from ..global_config import (
    global_config_path,
    is_trusted_admin_origin,
    load_global_config,
    normalize_public_url,
    save_global_config,
)

_PROBE_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
_MAX_PROBE_BODY_BYTES = 4096


class DeviceUrlUpdateInput(BaseModel):
    device_url: str = ""


class DeviceUrlCheckInput(BaseModel):
    device_url: Optional[str] = None


def _normalize_device_url_input(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered.startswith("wss://"):
        text = "https://" + text[6:]
    elif lowered.startswith("ws://"):
        text = "http://" + text[5:]
    normalized = normalize_public_url(text, field_name="public.device_url")
    if urlsplit(normalized).path:
        raise ValueError("public.device_url must be a base origin without a path (e.g. https://device.example.com)")
    return normalized


def _gateway_snapshot(
    *,
    registry_root: Optional[Path] = None,
    device_gateway_enabled: Optional[bool] = None,
    device_gateway_host: Optional[str] = None,
    device_gateway_port: Optional[int] = None,
) -> dict[str, Any]:
    cfg = load_global_config(root=registry_root)
    gw = cfg.get("device_gateway") if isinstance(cfg.get("device_gateway"), dict) else {}
    public = cfg.get("public") if isinstance(cfg.get("public"), dict) else {}
    enabled = (
        bool(device_gateway_enabled)
        if device_gateway_enabled is not None
        else bool(gw.get("enabled", True))
    )
    host = str(device_gateway_host or gw.get("host") or "127.0.0.1")
    port = int(device_gateway_port if device_gateway_port is not None else gw.get("port", 1416))
    return {
        "device_url": str(public.get("device_url") or ""),
        "web_url": str(public.get("web_url") or ""),
        "device_gateway_enabled": enabled,
        "device_gateway_listen": f"{host}:{port}",
        "config_path": str(global_config_path(root=registry_root)),
    }


async def probe_device_gateway_url(
    device_url: str,
    *,
    gateway_listen: str = "127.0.0.1:1416",
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> dict[str, Any]:
    """Check `{device_url}/api/ready` without following redirects so auth walls are detected."""
    probe_url = f"{device_url.rstrip('/')}/api/ready"
    client_kwargs: dict[str, Any] = {
        "timeout": _PROBE_TIMEOUT,
        "follow_redirects": False,
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            async with client.stream("GET", probe_url, headers={"Accept": "application/json"}) as response:
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    remaining = _MAX_PROBE_BODY_BYTES - total
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    total += len(chunks[-1])
                status_code = response.status_code
                location = response.headers.get("location", "")
                content_type = response.headers.get("content-type", "")
                raw_body = b"".join(chunks)
    except httpx.TimeoutException:
        return {
            "ok": False,
            "code": "timeout",
            "status_code": None,
            "probe_url": probe_url,
            "detail": "Connection timed out while checking /api/ready. Verify DNS and reverse proxy connectivity.",
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "code": "unreachable",
            "status_code": None,
            "probe_url": probe_url,
            "detail": f"Unable to reach {probe_url}: {exc}",
        }

    if status_code in {301, 302, 303, 307, 308}:
        parsed_target = urlsplit(device_url)
        parsed_location = urlsplit(location)
        if (
            parsed_target.scheme == "http"
            and parsed_location.scheme == "https"
            and parsed_location.hostname == parsed_target.hostname
            and parsed_location.path in {"/api/ready", ""}
        ):
            return {
                "ok": False,
                "code": "http_to_https_redirect",
                "status_code": status_code,
                "probe_url": probe_url,
                "location": location,
                "detail": "The endpoint redirected from http:// to https://. Use the https:// URL instead.",
            }
        return {
            "ok": False,
            "code": "auth_redirect",
            "status_code": status_code,
            "probe_url": probe_url,
            "location": location,
            "detail": (
                "Received a redirect instead of Device Gateway readiness. "
                "Ensure browser login protection (such as Access/SSO) is disabled on the device domain."
            ),
        }

    if status_code in {401, 403}:
        return {
            "ok": False,
            "code": "auth_blocked",
            "status_code": status_code,
            "probe_url": probe_url,
            "detail": (
                f"Blocked by upstream authentication or WAF (HTTP {status_code}). "
                "The device domain must allow direct Bearer token traffic to Device Gateway."
            ),
        }

    if status_code in {502, 503, 504}:
        return {
            "ok": False,
            "code": "bad_gateway",
            "status_code": status_code,
            "probe_url": probe_url,
            "detail": (
                f"Reverse proxy returned HTTP {status_code}. "
                f"Check that the proxy forwards to Device Gateway at {gateway_listen}."
            ),
        }

    data: Optional[dict[str, Any]] = None
    if raw_body:
        try:
            import json
            parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = None

    if status_code == 200 and isinstance(data, dict):
        if data.get("web") is True:
            return {
                "ok": False,
                "code": "wrong_target_web",
                "status_code": status_code,
                "probe_url": probe_url,
                "detail": (
                    f"This URL points to the Web Client instead of Device Gateway. "
                    f"Forward the device domain to {gateway_listen}."
                ),
            }
        if data.get("device_gateway") is True:
            return {
                "ok": True,
                "code": "ok",
                "status_code": status_code,
                "probe_url": probe_url,
                "detail": "Device Gateway is reachable.",
            }

    return {
        "ok": False,
        "code": "unexpected_response",
        "status_code": status_code,
        "probe_url": probe_url,
        "content_type": content_type,
        "detail": (
            f"Unexpected response (HTTP {status_code}) from /api/ready. "
            f"Verify that this domain forwards directly to Device Gateway ({gateway_listen})."
        ),
    }


def register_gateway_routes(
    app: FastAPI,
    *,
    registry_root: Optional[Path] = None,
    device_gateway_enabled: Optional[bool] = None,
    device_gateway_host: Optional[str] = None,
    device_gateway_port: Optional[int] = None,
    on_device_url_changed: Optional[Callable[[str], None]] = None,
) -> None:
    @app.middleware("http")
    async def gateway_admin_boundary(request: Request, call_next):
        if not request.url.path.startswith("/api/gateway"):
            return await call_next(request)
        trusted_origin = is_trusted_admin_origin(
            request.headers.get("origin"),
            request_hostname=request.url.hostname,
            client_host=request.client.host if request.client else None,
            forwarded_host=request.headers.get("x-forwarded-host"),
            root=registry_root,
        )
        if not trusted_origin:
            return JSONResponse(
                {"detail": "Gateway settings require the trusted management origin"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def _current_snapshot() -> dict[str, Any]:
        return _gateway_snapshot(
            registry_root=registry_root,
            device_gateway_enabled=device_gateway_enabled,
            device_gateway_host=device_gateway_host,
            device_gateway_port=device_gateway_port,
        )

    @app.get("/api/gateway/device-url", tags=["Gateway"])
    async def get_device_url_settings():
        return _current_snapshot()

    @app.put("/api/gateway/device-url", tags=["Gateway"])
    async def update_device_url_settings(input_data: DeviceUrlUpdateInput):
        try:
            normalized = _normalize_device_url_input(input_data.device_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cfg = load_global_config(root=registry_root)
        public = dict(cfg.get("public") or {})
        public["device_url"] = normalized
        cfg["public"] = public
        try:
            save_global_config(cfg, root=registry_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if on_device_url_changed is not None:
            on_device_url_changed(normalized)
        return _current_snapshot()

    @app.post("/api/gateway/device-url/check", tags=["Gateway"])
    async def check_device_url_settings(input_data: Optional[DeviceUrlCheckInput] = None):
        snapshot = _current_snapshot()
        raw_url = input_data.device_url if input_data is not None and input_data.device_url is not None else snapshot["device_url"]
        try:
            normalized = _normalize_device_url_input(raw_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not normalized:
            raise HTTPException(status_code=400, detail="Enter a public device URL to check.")
        result = await probe_device_gateway_url(
            normalized,
            gateway_listen=snapshot["device_gateway_listen"],
        )
        result["device_url"] = normalized
        return result
