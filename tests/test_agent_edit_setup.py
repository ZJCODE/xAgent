"""Tests for web Edit Setup schema/apply aligned with CLI config_editor."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from tests import WEB_FIXTURE

from xagent.interfaces.cli.config_editor import (
    apply_agent_edit_setup,
    build_agent_edit_setup_schema,
    load_config,
)
from xagent.interfaces.web.server import WebClientServer


def _write_agent(root: Path, *, anthropic: bool = False) -> Path:
    agent_dir = root / "agents" / "demo"
    agent_dir.mkdir(parents=True)
    provider = (
        {
            "name": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key": "anthropic-key",
            "model": "claude-sonnet-4-20250514",
        }
        if anthropic
        else {
            "name": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "openai-key",
            "model": "gpt-5.4-mini",
        }
    )
    (agent_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "provider": provider,
                "search": {"provider": "none"},
                "image_generation": {"provider": "none"},
                "channels": {"api": {"host": "127.0.0.1", "port": 8010}},
                "web": {"api_url": "http://127.0.0.1:8010"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (agent_dir / "identity.md").write_text("# Identity\n\nDemo.\n", encoding="utf-8")
    (root / "agents.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "active_agent": "demo",
                "agents": {"demo": {"path": str(agent_dir), "title": "Demo"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return agent_dir


class AgentEditSetupHelperTests(unittest.TestCase):
    def test_schema_features_exclude_channel_setup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent_dir = _write_agent(Path(tmpdir))
            schema = build_agent_edit_setup_schema(load_config(agent_dir))

        self.assertEqual(
            [row["id"] for row in schema["features"]],
            ["model", "search", "image_generation", "observability"],
        )
        self.assertIn("gpt-5.4-mini", schema["model"]["models"]["openai"])
        self.assertFalse(schema["features"][3]["disabled"])
        self.assertNotIn("voice", schema)

    def test_legacy_voice_apply_preserves_other_channel_settings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent_dir = _write_agent(Path(tmpdir))
            config = load_config(agent_dir)
            config["channels"]["voice"] = {
                "api_key": "voice-key",
                "interruptions": False,
            }
            (agent_dir / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            result = apply_agent_edit_setup(
                agent_dir,
                "voice",
                {"voice": "Nina", "interruptions": True},
            )
            updated = load_config(agent_dir)["channels"]["voice"]
        self.assertTrue(result["changed"])
        self.assertEqual(updated["voice"], "Nina")
        self.assertIs(updated["interruptions"], True)
        self.assertNotIn("languages", updated)

    def test_observability_disabled_for_anthropic_model_api(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent_dir = _write_agent(Path(tmpdir), anthropic=True)
            schema = build_agent_edit_setup_schema(load_config(agent_dir))

        observability = next(row for row in schema["features"] if row["id"] == "observability")
        self.assertTrue(observability["disabled"])
        self.assertFalse(schema["observability"]["available"])

    def test_apply_search_and_observability(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent_dir = _write_agent(Path(tmpdir))
            search = apply_agent_edit_setup(agent_dir, "search", {"provider": "openai"})
            image = apply_agent_edit_setup(agent_dir, "image_generation", {"provider": "openai"})
            with self.assertRaisesRegex(ValueError, "Unsupported setup feature"):
                apply_agent_edit_setup(agent_dir, "image", {"provider": "openai"})
            observability = apply_agent_edit_setup(
                agent_dir,
                "observability",
                {
                    "enabled": True,
                    "public_key": "pk-lf-test",
                    "secret_key": "sk-lf-test",
                    "base_url": "https://cloud.langfuse.com",
                },
            )
            config = load_config(agent_dir)

        self.assertTrue(search["restart_required"])
        self.assertTrue(image["changed"])
        self.assertTrue(observability["changed"])
        self.assertEqual(config["search"]["provider"], "openai")
        self.assertEqual(config["image_generation"]["provider"], "openai")
        self.assertTrue(config["observability"]["enabled"])

    def test_apply_model_update(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agent_dir = _write_agent(Path(tmpdir))
            result = apply_agent_edit_setup(
                agent_dir,
                "model",
                {"provider": "deepseek", "model": "deepseek-v4-pro", "api_key": "deepseek-key"},
            )
            config = load_config(agent_dir)
            schema = build_agent_edit_setup_schema(config)

        self.assertTrue(result["changed"])
        self.assertEqual(config["provider"]["name"], "deepseek")
        self.assertEqual(config["provider"]["model"], "deepseek-v4-pro")
        self.assertEqual(config["search"], {"provider": "none"})
        self.assertNotIn("supports_vision", config["provider"])
        self.assertFalse(schema["model"]["current"]["supports_vision"])
        self.assertEqual(schema["model"]["default_models"]["deepseek"], "deepseek-flash")
        self.assertEqual(schema["model"]["current"]["model"], "deepseek-v4-pro")
        self.assertEqual(
            schema["model"]["models"]["openai"],
            ["gpt-6.1-terra", "gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-astra"],
        )
        self.assertEqual(
            schema["model"]["models"]["deepseek"],
            ["deepseek-flash", "deepseek-v4-pro"],
        )

    def test_model_update_preserves_selected_search_and_credentials(self):
        for search_provider, expected_key in (("openai", "openai-key"), ("deepseek", "search-key")):
            with self.subTest(search_provider=search_provider), tempfile.TemporaryDirectory() as tmpdir:
                agent_dir = _write_agent(Path(tmpdir))
                config = load_config(agent_dir)
                config["search"] = {"provider": search_provider}
                if search_provider == "deepseek":
                    config["search"]["api_key"] = "search-key"
                (agent_dir / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

                apply_agent_edit_setup(
                    agent_dir,
                    "model",
                    {"provider": "deepseek", "model": "deepseek-flash", "api_key": "new-model-key"},
                )

                self.assertEqual(load_config(agent_dir)["search"], {
                    "provider": search_provider,
                    "api_key": expected_key,
                })


class AgentEditSetupRouteTests(unittest.TestCase):
    def test_config_view_masks_keys_and_shared_write_endpoint_preserves_them(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            agent_dir = _write_agent(root)
            client = TestClient(WebClientServer(
                static_dir=WEB_FIXTURE,
                host="127.0.0.1", port=1416, api_url="http://127.0.0.1:8010",
                config_dir=str(agent_dir), registry_root=root,
            ).app)
            viewed = client.get("/api/agent/config")
            self.assertEqual(viewed.status_code, 200)
            self.assertNotIn("openai-key", viewed.json()["config"])
            data = yaml.safe_load(viewed.json()["config"])
            data["provider"]["model"] = "new-model"
            updated = client.put("/api/agent/config", json={"config": yaml.safe_dump(data)})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(load_config(agent_dir)["provider"]["api_key"], "openai-key")
            self.assertEqual(load_config(agent_dir)["provider"]["model"], "new-model")
            self.assertNotIn("openai-key", updated.json()["config"])

    def test_web_routes_expose_schema_and_apply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            agent_dir = _write_agent(root)
            server = WebClientServer(
                static_dir=WEB_FIXTURE,
                host="127.0.0.1",
                port=1416,
                api_url="http://127.0.0.1:8010",
                config_dir=str(agent_dir),
                registry_root=root,
            )
            client = TestClient(server.app)

            schema_response = client.get("/api/agent/setup-schema")
            original_config = load_config(agent_dir)
            for provider in ("qwen", "dashscope", "qwen_search", "qwen_web_search"):
                with self.subTest(provider=provider):
                    rejected = client.post(
                        "/api/agent/setup/search",
                        json={"provider": provider, "api_key": "feature-key"},
                    )
                    self.assertEqual(rejected.status_code, 400)
                    self.assertIn("Unsupported search provider", rejected.json()["detail"])
                    self.assertEqual(load_config(agent_dir), original_config)

            apply_response = client.post("/api/agent/setup/search", json={"provider": "deepseek", "api_key": "deepseek-key"})
            image_response = client.post(
                "/api/agent/setup/image_generation",
                json={"provider": "openai"},
            )
            voice_response = client.post(
                "/api/agent/setup/voice",
                json={
                    "voice_api_key": "voice-key",
                    "voice": "Nina",
                    "interruptions": True,
                },
            )

            self.assertEqual(schema_response.status_code, 200)
            schema = schema_response.json()
            self.assertEqual([row["id"] for row in schema["search"]["providers"]], ["none", "openai", "deepseek"])
            self.assertIn("qwen", [row["id"] for row in schema["model"]["providers"]])
            self.assertIn("qwen", [row["id"] for row in schema["image_generation"]["providers"]])
            feature_ids = [row["id"] for row in schema_response.json()["features"]]
            self.assertEqual(feature_ids, ["model", "search", "image_generation", "observability"])
            self.assertEqual(apply_response.status_code, 200)
            self.assertEqual(apply_response.json()["feature"], "search")
            self.assertTrue(apply_response.json()["restart_required"])
            self.assertEqual(image_response.status_code, 200)
            self.assertEqual(image_response.json()["feature"], "image_generation")
            self.assertEqual(voice_response.status_code, 200)
            self.assertEqual(voice_response.json()["feature"], "voice")
            self.assertEqual(voice_response.json()["restart_channel"], "api")
            self.assertEqual(load_config(agent_dir)["image_generation"]["provider"], "openai")
            voice = load_config(agent_dir)["channels"]["voice"]
            self.assertEqual(voice["voice"], "Nina")
            self.assertIs(voice["interruptions"], True)


if __name__ == "__main__":
    unittest.main()
