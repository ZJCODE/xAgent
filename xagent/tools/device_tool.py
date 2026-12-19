"""One tool for discovery and arbitrary external-device capabilities."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import ValidationError

from ..integrations.devices.service import CallRequest, DeviceService
from ..utils.tool_decorator import function_tool


def create_device_tool(service: DeviceService, *, before_send=None):
    @function_tool(
        name="device",
        description="List connected devices and their capabilities or invoke a capability.",
        param_descriptions={
            "device_id": "Exact device ID. Required for call, optional list filter.",
            "capability": "Declared name. Required for call, optional list filter.",
            "params": "Call arguments matching the device's capability schema.",
            "location": "Exact list filter only.",
            "timeout_seconds": "Call deadline, 0.1–120 seconds.",
        },
    )
    async def device(
        action: Literal["list", "call"], device_id: str = "", capability: str = "",
        params: dict = None, location: str = "", timeout_seconds: float | None = None,
    ) -> dict:
        def failure(code, message):
            return {"status": "error", "code": code, "message": message}

        if not isinstance(action, str) or action not in {"list", "call"}:
            return failure("invalid_arguments", "action must be list or call")
        if any(not isinstance(value, str) for value in (device_id, capability, location)):
            return failure("invalid_arguments", "device_id, capability and location must be strings")
        if action == "call" and (not device_id or not capability or location):
            return failure("invalid_arguments", "call requires device_id and capability, without location")
        if params is not None and not isinstance(params, dict):
            return failure("invalid_arguments", "params must be an object")
        if action == "list" and params is not None:
            return failure("invalid_arguments", "params is only valid for call")
        if action == "list" and timeout_seconds is not None:
            return failure("invalid_arguments", "timeout_seconds is only valid for call")
        try:
            if params is not None:
                json.dumps(params, allow_nan=False)
        except (ValueError, TypeError):
            return failure("invalid_arguments", "params must contain valid JSON values")
        if action == "list":
            return service.list_devices(device_id=device_id, location=location, capability=capability)
        try:
            request = CallRequest(device_id=device_id, capability=capability, params=params or {}, timeout_seconds=timeout_seconds)
        except ValidationError:
            return failure("invalid_arguments", "Invalid device_id, capability or params")
        kwargs = {"before_send": before_send} if before_send is not None else {}
        return await service.call(request, **kwargs)

    device.is_available = lambda: bool(service.credentials.digests)
    return device
