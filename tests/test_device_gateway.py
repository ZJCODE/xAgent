"""End-to-end tests for Device Gateway isolation and WebClient same-origin voice proxying."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import uvicorn
import yaml
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests import WEB_FIXTURE
import tests.test_device_execution as device_test
from xagent.integrations.api import ApiChannelAdapter
from xagent.integrations.devices.service import CallRequest, DeviceService
from xagent.interfaces.cli.agents import register_agent
from xagent.interfaces.global_config import save_global_config
from xagent.interfaces.server import AgentHTTPServer
from xagent.interfaces.web import WebClientServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _BackgroundHTTPServer:
    """Run a real AgentHTTPServer on an ephemeral localhost port for proxy tests."""

    def __init__(self, app, port: int) -> None:
        self.port = port
        self._config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
        self._server = uvicorn.Server(self._config)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._server.serve())

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("Background AgentHTTPServer failed to start")

    def call_coro(self, coro, timeout: float = 5.0):
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=timeout)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _write_agent_dir(path: Path, *, port: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    config = {
        "provider": {"name": "openai", "api_key": "test-key", "model": "gpt-5.4-mini"},
        "channels": {"api": {"host": "127.0.0.1", "port": port}},
    }
    (path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (path / "identity.md").write_text("# Identity\n\nTest.\n", encoding="utf-8")


class DeviceGatewayAndVoiceProxyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.port_a = _free_port()
        self.port_b = _free_port()
        self.dir_a = self.root / "agents" / "alpha"
        self.dir_b = self.root / "agents" / "beta"
        _write_agent_dir(self.dir_a, port=self.port_a)
        _write_agent_dir(self.dir_b, port=self.port_b)
        register_agent("alpha", path=self.dir_a, make_active=True, root=self.root)
        register_agent("beta", path=self.dir_b, root=self.root)

        save_global_config(
            {
                "public": {
                    "web_url": "https://xagent.example.com",
                    "device_url": "https://device.example.com",
                }
            },
            root=self.root,
        )

        self.service_a = DeviceService(
            device_test.device_config(),
            self.dir_a / ".devices.json",
            workspace=self.dir_a,
        )
        self.service_a.start()
        self.service_b = DeviceService(
            device_test.device_config(),
            self.dir_b / ".devices.json",
            workspace=self.dir_b,
        )
        self.service_b.start()

        agent_a = device_test.ToolChatAgent(self.service_a)
        agent_b = device_test.ToolChatAgent(self.service_b)
        adapter_a = ApiChannelAdapter(
            agent_a, contacts_file=self.dir_a / "contacts.json", tasks_dir=self.dir_a / "tasks", device_service=self.service_a
        )
        adapter_b = ApiChannelAdapter(
            agent_b, contacts_file=self.dir_b / "contacts.json", tasks_dir=self.dir_b / "tasks", device_service=self.service_b
        )
        self.http_a = AgentHTTPServer(config_dir=str(self.dir_a), agent=agent_a, api_adapter=adapter_a, runtime_managed=True)
        self.http_b = AgentHTTPServer(config_dir=str(self.dir_b), agent=agent_b, api_adapter=adapter_b, runtime_managed=True)

        self.bg_a = _BackgroundHTTPServer(self.http_a.app, self.port_a)
        self.bg_b = _BackgroundHTTPServer(self.http_b.app, self.port_b)
        self.bg_a.start()
        self.bg_b.start()
        self.addCleanup(self.bg_a.stop)
        self.addCleanup(self.bg_b.stop)

        self.web_server = WebClientServer(
            static_dir=WEB_FIXTURE,
            host="127.0.0.1",
            port=1415,
            api_url=f"http://127.0.0.1:{self.port_a}",
            config_dir=str(self.dir_a),
            initial_agent="alpha",
            registry_root=self.root,
        )
        self.device_client = TestClient(self.web_server.device_app)
        self.web_client = TestClient(self.web_server.app)

    def test_device_gateway_routes_multiple_agents_and_relays_commands_and_media(self):
        code_a = self.service_a.create_pairing()["pairing_code"]
        code_b = self.service_b.create_pairing()["pairing_code"]

        # Pair on alpha and beta through the single Device Gateway using /a/{agent}
        with self.device_client.websocket_connect(
            "/a/alpha/ws/devices/desk", headers={"Authorization": f"Bearer {code_a}"}
        ) as ws_a:
            ws_a.send_json(device_test.manifest("desk", capability="alpha.ping").model_dump())
            paired_a = ws_a.receive_json()
            self.assertEqual(paired_a["type"], "paired")
            token_a = paired_a["credential"]

        with self.device_client.websocket_connect(
            "/a/beta/ws/devices/desk", headers={"Authorization": f"Bearer {code_b}"}
        ) as ws_b:
            ws_b.send_json(device_test.manifest("desk", capability="beta.ping").model_dump())
            paired_b = ws_b.receive_json()
            self.assertEqual(paired_b["type"], "paired")
            token_b = paired_b["credential"]

        # Verify credentials are strictly isolated per agent
        self.assertTrue(self.service_a.authenticate("desk", f"Bearer {token_a}"))
        self.assertFalse(self.service_b.authenticate("desk", f"Bearer {token_a}"))

        # Reconnect to alpha and verify live command/result round-trip
        with self.device_client.websocket_connect(
            "/a/alpha/ws/devices/desk", headers={"Authorization": f"Bearer {token_a}"}
        ) as ws_a:
            ws_a.send_json(device_test.manifest("desk", capability="alpha.ping").model_dump())
            deadline = time.monotonic() + 2.0
            while "desk" not in self.service_a.devices and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("desk", self.service_a.devices)

            future = asyncio.run_coroutine_threadsafe(
                self.service_a.call(CallRequest(device_id="desk", capability="alpha.ping", params={"x": 1})),
                self.bg_a._loop,
            )
            cmd = ws_a.receive_json()
            self.assertEqual(cmd["type"], "command")
            self.assertEqual(cmd["capability"], "alpha.ping")
            ws_a.send_json({"type": "result", "command_id": cmd["command_id"], "ok": True, "data": {"pong": 1}})
            result = future.result(timeout=3.0)
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["data"], {"pong": 1})

        # Streaming media upload preserves Content-Length, SHA-256, and auth
        att_id = "550e8400-e29b-41d4-a716-446655440000"
        payload = b"hello device media bytes"
        digest = hashlib.sha256(payload).hexdigest()
        upload_resp = self.device_client.put(
            f"/a/alpha/api/device-media/desk/{att_id}?filename=note.txt",
            content=payload,
            headers={
                "Authorization": f"Bearer {token_a}",
                "Content-Type": "text/plain",
                "Content-Length": str(len(payload)),
                "X-Content-SHA256": digest,
            },
        )
        self.assertEqual(upload_resp.status_code, 201, upload_resp.text)
        body = upload_resp.json()
        self.assertEqual(body["attachment_id"], att_id)
        self.assertEqual(body["sha256"], digest)
        self.assertEqual(body["size_bytes"], len(payload))

        # Unauthorized media upload returns 401 with WWW-Authenticate
        unauth = self.device_client.put(
            "/a/alpha/api/device-media/desk/550e8400-e29b-41d4-a716-446655440001?filename=note.txt",
            content=payload,
            headers={"Authorization": "Bearer wrong", "Content-Type": "text/plain", "Content-Length": str(len(payload))},
        )
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(unauth.headers.get("www-authenticate"), "Bearer")

        # Node installer scripts pass through per agent
        for platform in ("linux-node", "mac-node"):
            script = self.device_client.get(f"/a/alpha/api/{platform}")
            self.assertEqual(script.status_code, 200)
            self.assertIn("install_node", script.text)

    def test_device_gateway_strict_allowlist_blocks_admin_chat_and_unknown_agents(self):
        self.assertEqual(self.device_client.get("/api/ready").status_code, 200)
        blocked_gets = (
            "/",
            "/api/agent/config",
            "/api/agent/info",
            "/api/devices",
            "/api/agents",
            "/a/alpha/api/agent/config",
            "/a/alpha/api/devices",
            "/a/unknown/api/linux-node",
            "/a/alpha/api/linux-node/..%2Fsecret",
            "/a/alpha/api/linux-node/mips",
        )
        for path in blocked_gets:
            with self.subTest(path=path):
                self.assertEqual(self.device_client.get(path).status_code, 404)

        for path in ("/chat", "/api/devices/pairing", "/a/alpha/chat", "/a/alpha/api/devices/pairing"):
            with self.subTest(post=path):
                self.assertEqual(self.device_client.post(path, json={}).status_code, 404)

        # Unknown agent or bad auth on device WS closes with 1008
        for ws_path in ("/a/unknown/ws/devices/desk", "/a/alpha/ws/devices/desk?token=bad"):
            with self.subTest(ws_path=ws_path):
                with self.assertRaises(WebSocketDisconnect) as exc:
                    with self.device_client.websocket_connect(ws_path):
                        pass
                self.assertEqual(exc.exception.code, 1008)

        # Browser voice socket is NOT mounted on Device Gateway
        with self.assertRaises(WebSocketDisconnect):
            with self.device_client.websocket_connect("/ws/voice/test?token=voice_1"):
                pass

    def test_device_gateway_returns_1013_when_agent_api_offline(self):
        offline_port = _free_port()
        offline_dir = self.root / "agents" / "gamma"
        _write_agent_dir(offline_dir, port=offline_port)
        register_agent("gamma", path=offline_dir, root=self.root)

        self.assertEqual(self.device_client.get("/a/gamma/api/linux-node").status_code, 503)
        with self.device_client.websocket_connect("/a/gamma/ws/devices/desk?token=dvc_1") as ws:
            with self.assertRaises(WebSocketDisconnect) as exc:
                ws.receive_text()
            self.assertEqual(exc.exception.code, 1013)

    def test_web_client_proxies_same_origin_browser_voice_and_blocks_device_sockets(self):
        # Device sockets are NOT proxied on WebClient (1415)
        with self.web_client.websocket_connect("/ws/devices/desk?token=pair_x") as ws:
            with self.assertRaises(WebSocketDisconnect) as exc:
                ws.receive_text()
            self.assertEqual(exc.exception.code, 1008)

        # Invalid browser voice ticket is rejected cleanly with 1008
        with self.assertRaises(WebSocketDisconnect) as exc:
            with self.web_client.websocket_connect("/ws/voice/web-voice-1?token=invalid"):
                pass
        self.assertEqual(exc.exception.code, 1008)

        # Valid browser voice ticket relays both text & binary frames through WebClient -> local Agent API
        ticket = self.service_a.create_browser_voice_session()
        received_frames: list[dict] = []

        def _fake_voice_runtime(agent, config, bridge, options):
            class _FakeMic:
                def __init__(self):
                    self.consuming = asyncio.Event()
                    self.consuming.set()
                    self.chunks: list[bytes] = []

                def push_audio(self, data: bytes):
                    self.chunks.append(data)
                    received_frames.append({"bytes": data})

                def start_input(self, stream_id):
                    received_frames.append({"input_start": stream_id})

                def end_input(self, stream_id):
                    received_frames.append({"input_end": stream_id})

            class _FakePlayer:
                stream_sample_rate = 24000
                sent_samples = 0

                def accepts_playback(self, _pid):
                    return True

            class _FakeRuntime:
                async def run_forever(self):
                    await asyncio.sleep(5)

            return _FakeRuntime(), _FakeMic(), _FakePlayer()

        # Patch voice config and runtime factory inside the live AgentHTTPServer process
        self.http_a.api.voice_config = {"api_key": "fake-soniox-key"}
        with patch("xagent.interfaces.server.device_routes.create_websocket_voice_runtime", side_effect=_fake_voice_runtime):
            with self.web_client.websocket_connect(
                f"/ws/voice/{ticket['session_id']}?token={ticket['token']}"
            ) as voice_ws:
                voice_ws.send_json({
                    "type": "hello",
                    "audio_protocol": 2,
                    "codec": "pcm_s16le",
                    "name": "Browser microphone",
                    "profile": "headset",
                    "echo_managed": True,
                })
                ready = voice_ws.receive_json()
                self.assertEqual(ready["type"], "ready")
                self.assertEqual(ready["device_id"], ticket["session_id"])

                # Text ping -> pong over proxy
                voice_ws.send_json({"type": "ping"})
                self.assertEqual(voice_ws.receive_json(), {"type": "pong"})

                # Binary audio chunk relayed intact
                voice_ws.send_bytes(b"XAV2-audio-payload")
                voice_ws.send_json({"type": "stop"})

        deadline = time.monotonic() + 2.0
        while not any("bytes" in f for f in received_frames) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn({"bytes": b"XAV2-audio-payload"}, received_frames)

    def test_devices_status_exposes_public_device_url_and_honors_public_web_origin(self):
        with patch("xagent.interfaces.global_config.management_root", return_value=self.root):
            client = TestClient(self.http_a.app)
            # Behind reverse proxy rewriting Host to testserver/127.0.0.1, Origin matching public.web_url succeeds
            resp = client.get("/api/devices", headers={"Origin": "https://xagent.example.com"})
            self.assertEqual(resp.status_code, 200, resp.text)
            payload = resp.json()
            self.assertEqual(payload["api_url"], "wss://device.example.com/a/alpha")
            self.assertEqual(payload["local_api_url"], f"ws://127.0.0.1:{self.port_a}")

            # Untrusted origin is still rejected
            denied = client.get("/api/devices", headers={"Origin": "https://evil.example"})
            self.assertEqual(denied.status_code, 403)


class GatewaySettingsRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name) / ".xagent"
        self.root.mkdir(parents=True, exist_ok=True)
        self.static_dir = Path(self.tmpdir.name) / "static"
        self.static_dir.mkdir(parents=True, exist_ok=True)
        (self.static_dir / "index.html").write_text("<html><body>xAgent</body></html>", encoding="utf-8")

        save_global_config(
            {
                "web": {"enabled": True, "host": "127.0.0.1", "port": 1415},
                "device_gateway": {"enabled": True, "host": "127.0.0.1", "port": 1416},
                "public": {
                    "web_url": "https://xagent.example.com",
                    "device_url": "",
                    "trusted_proxies": ["127.0.0.1", "::1"],
                },
            },
            root=self.root,
        )
        self.server = WebClientServer(
            host="127.0.0.1",
            port=1415,
            api_url="http://127.0.0.1:8010",
            config_dir=str(self.root),
            static_dir=self.static_dir,
            registry_root=self.root,
        )
        self.client = TestClient(self.server.app)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_get_put_and_clear_device_url_preserves_other_global_config(self):
        resp = self.client.get("/api/gateway/device-url")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["device_url"], "")
        self.assertEqual(data["web_url"], "https://xagent.example.com")
        self.assertTrue(data["device_gateway_enabled"])
        self.assertEqual(data["device_gateway_listen"], "127.0.0.1:1416")

        # Accepts wss:// and normalizes to https:// origin
        put_resp = self.client.put(
            "/api/gateway/device-url",
            json={"device_url": "wss://device.example.com/"},
            headers={"Origin": "https://xagent.example.com"},
        )
        self.assertEqual(put_resp.status_code, 200, put_resp.text)
        updated = put_resp.json()
        self.assertEqual(updated["device_url"], "https://device.example.com")
        self.assertEqual(updated["web_url"], "https://xagent.example.com")
        self.assertEqual(self.server.public_device_url, "https://device.example.com")

        # Rejects path/query in public.device_url
        bad = self.client.put(
            "/api/gateway/device-url",
            json={"device_url": "https://device.example.com/a/alpha"},
        )
        self.assertEqual(bad.status_code, 400)

        # Clears cleanly
        cleared = self.client.put("/api/gateway/device-url", json={"device_url": ""})
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["device_url"], "")
        self.assertEqual(cleared.json()["web_url"], "https://xagent.example.com")

    def test_gateway_routes_enforce_trusted_admin_origin(self):
        for method, path, body in [
            ("GET", "/api/gateway/device-url", None),
            ("PUT", "/api/gateway/device-url", {"device_url": "https://evil.example"}),
            ("POST", "/api/gateway/device-url/check", {"device_url": "https://device.example.com"}),
        ]:
            resp = self.client.request(
                method,
                path,
                json=body,
                headers={"Origin": "https://untrusted.example"},
            )
            self.assertEqual(resp.status_code, 403, f"{method} {path} should reject untrusted origin")

    def test_probe_device_gateway_url_classifies_readiness_and_misconfigurations(self):
        import httpx
        from xagent.interfaces.web.gateway_routes import probe_device_gateway_url

        async def _run_cases():
            # 1. Real Device Gateway app (port 1416) -> ok
            gw_result = await probe_device_gateway_url(
                "https://device.example.com",
                transport=httpx.ASGITransport(app=self.server.device_app),
            )
            self.assertTrue(gw_result["ok"])
            self.assertEqual(gw_result["code"], "ok")

            # 2. Accidentally pointed to WebClient app (port 1415) -> wrong_target_web
            web_result = await probe_device_gateway_url(
                "https://device.example.com",
                transport=httpx.ASGITransport(app=self.server.app),
            )
            self.assertFalse(web_result["ok"])
            self.assertEqual(web_result["code"], "wrong_target_web")

            # 3. Redirected to Cloudflare Access / SSO login -> auth_redirect
            auth_redirect = await probe_device_gateway_url(
                "https://device.example.com",
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        302,
                        headers={"Location": "https://team.cloudflareaccess.com/cdn-cgi/access/login"},
                    )
                ),
            )
            self.assertFalse(auth_redirect["ok"])
            self.assertEqual(auth_redirect["code"], "auth_redirect")

            # 4. http -> https redirect on same host -> http_to_https_redirect
            scheme_redirect = await probe_device_gateway_url(
                "http://device.example.com",
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        301,
                        headers={"Location": "https://device.example.com/api/ready"},
                    )
                ),
            )
            self.assertFalse(scheme_redirect["ok"])
            self.assertEqual(scheme_redirect["code"], "http_to_https_redirect")

            # 5. WAF / Access 403 -> auth_blocked
            blocked = await probe_device_gateway_url(
                "https://device.example.com",
                transport=httpx.MockTransport(lambda req: httpx.Response(403, text="Forbidden")),
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["code"], "auth_blocked")

            # 6. Upstream offline 502 -> bad_gateway
            bad_gw = await probe_device_gateway_url(
                "https://device.example.com",
                transport=httpx.MockTransport(lambda req: httpx.Response(502, text="Bad Gateway")),
            )
            self.assertFalse(bad_gw["ok"])
            self.assertEqual(bad_gw["code"], "bad_gateway")

        asyncio.run(_run_cases())

    def test_check_endpoint_validates_and_returns_probe_result(self):
        empty = self.client.post("/api/gateway/device-url/check", json={})
        self.assertEqual(empty.status_code, 400)

        fake_result = {
            "ok": True,
            "code": "ok",
            "status_code": 200,
            "probe_url": "https://device.example.com/api/ready",
            "detail": "Device Gateway is reachable.",
        }
        with patch("xagent.interfaces.web.gateway_routes.probe_device_gateway_url", return_value=fake_result) as mocked:
            resp = self.client.post(
                "/api/gateway/device-url/check",
                json={"device_url": "wss://device.example.com"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            payload = resp.json()
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["device_url"], "https://device.example.com")
            mocked.assert_called_once_with("https://device.example.com", gateway_listen="127.0.0.1:1416")


if __name__ == "__main__":
    unittest.main()
