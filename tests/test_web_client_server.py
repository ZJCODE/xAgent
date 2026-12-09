"""Tests for the web client server."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests import WEB_FIXTURE

from xagent.interfaces.cli.agents import register_agent
from xagent.interfaces.web import WebClientServer


def _write_agent(path: Path, *, model: str, port: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    config = {
        "provider": {
            "name": "openai",
            "api_key": "test-key",
            "model": model,
        },
        "channels": {"api": {"host": "127.0.0.1", "port": port}},
    }
    (path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (path / "identity.md").write_text("# Identity\n\nTest agent.\n", encoding="utf-8")


class WebClientServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_client_serves_spa_shell(self):
        server = WebClientServer(
            static_dir=WEB_FIXTURE,
            host="127.0.0.1",
            port=1415,
            api_url="http://127.0.0.1:8010",
        )
        client = TestClient(server.app)

        for path in ("/", "/chat", "/memory", "/workspace", "/message", "/agent", "/skills", "/tasks", "/channels", "/devices", "/voice"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn("text/html", response.headers.get("content-type", ""))

    async def test_web_client_requires_ui_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            static_dir = Path(tmp) / "static"
            static_dir.mkdir()
            with self.assertRaises(FileNotFoundError):
                WebClientServer(
                    host="127.0.0.1",
                    port=1415,
                    api_url="http://127.0.0.1:8010",
                    static_dir=static_dir,
                )


class WebClientMultiAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.agent_a_path = self.root / "agents" / "agent_a"
        self.agent_b_path = self.root / "agents" / "agent_b"
        _write_agent(self.agent_a_path, model="agent-a-model", port=8010)
        _write_agent(self.agent_b_path, model="agent-b-model", port=9010)
        register_agent("agent_a", path=self.agent_a_path, make_active=True, root=self.root)
        register_agent("agent_b", path=self.agent_b_path, root=self.root)

    def _server(self) -> WebClientServer:
        return WebClientServer(
            static_dir=WEB_FIXTURE,
            host="127.0.0.1",
            port=1415,
            api_url="http://127.0.0.1:8010",
            config_dir=str(self.agent_a_path),
            initial_agent="agent_a",
            registry_root=self.root,
        )

    async def test_web_client_health_reports_api_reachability(self):
        client = TestClient(self._server().app)

        response = client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["web"])
        self.assertIn("api_reachable", payload)

    async def test_web_readiness_does_not_query_agent_runtime(self):
        server = self._server()
        with patch.object(server.session, "get_current_runtime_root", side_effect=AssertionError("Agent status lookup")):
            result = TestClient(server.app).get("/api/ready")
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["web"])
        self.assertIsInstance(result.json()["pid"], int)

    async def test_list_agents_endpoint_reports_both_agents(self):
        client = TestClient(self._server().app)

        response = client.get("/api/agents")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        names = {row["name"] for row in payload["agents"]}
        self.assertEqual(names, {"agent_a", "agent_b"})
        api_urls = {row["name"]: row["api_url"] for row in payload["agents"]}
        self.assertEqual(api_urls, {
            "agent_a": "http://127.0.0.1:8010",
            "agent_b": "http://127.0.0.1:9010",
        })
        self.assertEqual(payload["selected_agent"], "agent_a")
        self.assertEqual(payload["active_agent"], "agent_a")

    async def test_admin_routes_follow_the_selected_agent(self):
        client = TestClient(self._server().app)

        initial = client.get("/api/agent/info")
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json()["model"], "agent-a-model")

        select_response = client.post("/api/agents/select", json={"name": "agent_b"})
        self.assertEqual(select_response.status_code, 200)
        self.assertEqual(select_response.json()["selected_agent"], "agent_b")

        switched = client.get("/api/agent/info")
        self.assertEqual(switched.status_code, 200)
        self.assertEqual(switched.json()["model"], "agent-b-model")

    async def test_select_unknown_agent_returns_400(self):
        client = TestClient(self._server().app)

        response = client.post("/api/agents/select", json={"name": "nope"})

        self.assertEqual(response.status_code, 400)

    async def test_removed_clear_routes_are_unavailable_without_a_channel(self):
        server = self._server()
        client = TestClient(server.app)
        paths = ("/clear_messages", "/api/memory/clear", "/api/workspace/clear")
        registered = {route.path for route in server.app.routes}
        self.assertTrue(registered.isdisjoint(paths))
        for path in paths:
            with self.subTest(path=path):
                response = client.post(path)
                self.assertIn(response.status_code, (404, 405))

    async def test_offline_browsing_and_task_subscription_do_not_bootstrap_agent(self):
        with patch("xagent.interfaces.base.BaseAgentRunner.__init__", side_effect=AssertionError("model bootstrap")), patch(
            "xagent.interfaces.cli.agent_runtime.ensure_runtime"
        ) as ensure:
            with TestClient(self._server().app) as client:
                for path in ("/api/agent/info", "/api/agent/config", "/api/channels", "/api/tasks"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200, (path, response.text))
                with client.websocket_connect("/ws/tasks") as socket:
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        socket.receive_json()
                    self.assertEqual(closed.exception.code, 1013)
        ensure.assert_not_called()

    async def test_setup_schema_endpoint_returns_providers_and_models(self):
        client = TestClient(self._server().app)

        response = client.get("/api/agents/setup-schema")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("openai", {row["id"] for row in payload["providers"]})
        self.assertEqual(
            ["gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra"],
            payload["models"]["openai"],
        )
        self.assertTrue(all("Decide later" not in models for models in payload["models"].values()))
        self.assertIn("identity", payload["defaults"])

    async def test_create_agent_endpoint_registers_and_selects_new_agent(self):
        client = TestClient(self._server().app)
        payload = {
            "name": "agent_c",
            "title": "Agent C",
            "replace_existing": False,
            "selection": {
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": "test-key",
                "model": "gpt-5.4-mini",
                "identity": "# Identity\n\nCreated from web.\n",
            },
        }

        response = client.post("/api/agents", json=payload)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        names = {row["name"] for row in body["agents"]}
        self.assertIn("agent_c", names)
        self.assertEqual(body["selected_agent"], "agent_c")
        self.assertEqual(body["active_agent"], "agent_c")

        info = client.get("/api/agent/info")
        self.assertEqual(info.status_code, 200)
        self.assertEqual(info.json()["model"], "gpt-5.4-mini")
        config = yaml.safe_load((self.root / "agents" / "agent_c" / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["search"], {"provider": "openai"})

    async def test_create_deepseek_agent_enables_matching_search(self):
        client = TestClient(self._server().app)
        response = client.post("/api/agents", json={
            "name": "deepseek_agent",
            "selection": {
                "provider": "deepseek",
                "api_key": "deepseek-key",
                "model": "deepseek-flash",
            },
        })

        self.assertEqual(response.status_code, 200, response.text)
        config = yaml.safe_load(
            (self.root / "agents" / "deepseek_agent" / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(config["search"], {"provider": "deepseek"})

    async def test_create_duplicate_agent_returns_400(self):
        client = TestClient(self._server().app)
        payload = {
            "name": "agent_a",
            "selection": {
                "provider": "openai",
                "model": "gpt-5.4-mini",
                "identity": "# Identity\n\nDuplicate.\n",
            },
        }

        response = client.post("/api/agents", json=payload)

        self.assertEqual(response.status_code, 400)

    async def test_delete_agent_requires_matching_confirmation(self):
        client = TestClient(self._server().app)

        response = client.request(
            "DELETE",
            "/api/agents/agent_b",
            json={"confirm": "wrong"},
        )

        self.assertEqual(response.status_code, 400)

    async def test_delete_agent_removes_registry_entry_and_switches_selection(self):
        client = TestClient(self._server().app)
        client.post("/api/agents/select", json={"name": "agent_b"})

        response = client.request(
            "DELETE",
            "/api/agents/agent_b",
            json={"confirm": "agent_b"},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        names = {row["name"] for row in body["agents"]}
        self.assertEqual(names, {"agent_a"})
        self.assertEqual(body["selected_agent"], "agent_a")


class WebClientEmptyRegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    async def test_web_client_serves_ui_with_empty_registry(self):
        server = WebClientServer(
            static_dir=WEB_FIXTURE,
            host="127.0.0.1",
            port=1415,
            api_url="http://127.0.0.1:8010",
            config_dir=str(self.root),
            registry_root=self.root,
        )
        client = TestClient(server.app)

        agents_response = client.get("/api/agents")
        self.assertEqual(agents_response.status_code, 200)
        payload = agents_response.json()
        self.assertEqual(payload["agents"], [])
        self.assertEqual(payload["selected_agent"], "")

        schema_response = client.get("/api/agents/setup-schema")
        self.assertEqual(schema_response.status_code, 200)

        shell_response = client.get("/")
        self.assertEqual(shell_response.status_code, 200)

        admin_response = client.get("/api/agent/info")
        self.assertEqual(admin_response.status_code, 404)
