"""Tests for global host/gateway configuration, public URL resolution, and trusted origins."""

from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from xagent.interfaces.cli.agents import register_agent
from xagent.interfaces.cli.parser import build_parser
from xagent.interfaces.cli.runtime import handle_config, handle_web_open, handle_web_status
from xagent.interfaces.cli.web_client import (
    DEFAULT_DEVICE_GATEWAY_PORT,
    DEFAULT_WEB_CLIENT_PORT,
    device_gateway_config,
    web_client_config,
    web_client_local_url,
    web_client_public_url,
)
from xagent.interfaces.configuration import validate_agent_config
from xagent.interfaces.global_config import (
    default_global_config,
    global_config_path,
    is_trusted_admin_origin,
    load_global_config,
    normalize_public_url,
    resolve_device_public_url,
    save_global_config,
    validate_global_config,
)


def _write_agent(path: Path, *, port: int = 8010, public_url: str = "") -> dict:
    path.mkdir(parents=True, exist_ok=True)
    api: dict = {"host": "127.0.0.1", "port": port}
    if public_url:
        api["public_url"] = public_url
    config = {
        "provider": {"name": "openai", "api_key": "test-key", "model": "gpt-5.4-mini"},
        "channels": {"api": api},
    }
    (path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (path / "identity.md").write_text("# Identity\n\nTest.\n", encoding="utf-8")
    return config


class GlobalConfigValidationTests(unittest.TestCase):
    def test_defaults_when_file_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_global_config(root=Path(tmp))
        self.assertEqual(cfg, default_global_config())
        self.assertEqual(cfg["web"]["host"], "127.0.0.1")
        self.assertEqual(cfg["web"]["port"], DEFAULT_WEB_CLIENT_PORT)
        self.assertEqual(cfg["device_gateway"]["port"], DEFAULT_DEVICE_GATEWAY_PORT)
        self.assertEqual(cfg["public"]["web_url"], "")
        self.assertEqual(cfg["public"]["device_url"], "")
        self.assertEqual(cfg["public"]["trusted_proxies"], ["127.0.0.1", "::1"])

    def test_save_and_reload_normalizes_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_global_config(
                {
                    "web": {"host": "127.0.0.1", "port": 2415},
                    "device_gateway": {"host": "127.0.0.1", "port": 2416},
                    "public": {
                        "web_url": "HTTPS://xagent.example.com/",
                        "device_url": "https://device.example.com/edge/",
                        "trusted_proxies": ["127.0.0.1", "::1", "127.0.0.1"],
                    },
                },
                root=root,
            )
            loaded = load_global_config(root=root, strict=True)
        self.assertEqual(loaded["web"]["port"], 2415)
        self.assertEqual(loaded["device_gateway"]["port"], 2416)
        self.assertEqual(loaded["public"]["web_url"], "https://xagent.example.com")
        self.assertEqual(loaded["public"]["device_url"], "https://device.example.com/edge")
        self.assertEqual(loaded["public"]["trusted_proxies"], ["127.0.0.1", "::1"])

    def test_rejects_unknown_keys_and_port_collisions(self):
        with self.assertRaisesRegex(ValueError, "Unsupported global config key"):
            validate_global_config({"cloudflare": {"tunnel": "x"}})
        with self.assertRaisesRegex(ValueError, "Unsupported public key"):
            validate_global_config({"public": {"cloudflare_access": True}})
        with self.assertRaisesRegex(ValueError, "cannot listen on the same address"):
            validate_global_config({
                "web": {"host": "127.0.0.1", "port": 1415},
                "device_gateway": {"host": "127.0.0.1", "port": 1415},
            })

    def test_rejects_malformed_public_urls(self):
        for bad in (
            "ftp://example.com",
            "https://user:pass@example.com",
            "https://example.com?foo=bar",
            "https://example.com#frag",
            "https://",
            "ws://example.com",  # web_url disallows ws
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_public_url(bad, allow_ws=False)

    def test_legacy_agent_config_in_management_root_falls_back_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_agent(root)
            self.assertEqual(load_global_config(root=root), default_global_config())
            with self.assertRaisesRegex(ValueError, "per-agent config"):
                load_global_config(root=root, strict=True)

    def test_agent_config_validates_channels_api_public_url(self):
        cfg = {
            "provider": {"name": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
            "channels": {"api": {"host": "127.0.0.1", "port": 8010, "public_url": "https://work.example.com"}},
        }
        validate_agent_config(cfg)

        bad_cfg = {
            "provider": {"name": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
            "channels": {"api": {"public_url": "ftp://bad.example.com"}},
        }
        with self.assertRaisesRegex(ValueError, "channels.api.public_url"):
            validate_agent_config(bad_cfg)


class PublicUrlResolutionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work_dir = self.root / "agents" / "work"
        self.home_dir = self.root / "agents" / "home"
        self.work_cfg = _write_agent(self.work_dir, port=8010)
        self.home_cfg = _write_agent(self.home_dir, port=8011, public_url="https://home-only.example.com")
        register_agent("work", path=self.work_dir, make_active=True, root=self.root)
        register_agent("home", path=self.home_dir, root=self.root)

    def test_precedence_agent_override_then_global_device_url_then_local(self):
        save_global_config(
            {
                "public": {
                    "web_url": "https://xagent.example.com",
                    "device_url": "https://device.example.com",
                }
            },
            root=self.root,
        )
        # Registered agent with global device_url -> wss://device.example.com/a/work
        self.assertEqual(
            resolve_device_public_url(agent_config=self.work_cfg, config_dir=self.work_dir, root=self.root),
            "wss://device.example.com/a/work",
        )
        # Agent-specific override wins over global device_url
        self.assertEqual(
            resolve_device_public_url(agent_config=self.home_cfg, config_dir=self.home_dir, root=self.root),
            "wss://home-only.example.com",
        )
        # Unregistered standalone dir stays local so it is not misrouted through /a/<agent>
        standalone = self.root / "standalone"
        standalone_cfg = _write_agent(standalone, port=8020)
        self.assertEqual(
            resolve_device_public_url(agent_config=standalone_cfg, config_dir=standalone, root=self.root),
            "ws://127.0.0.1:8020",
        )

    def test_web_url_alone_does_not_leak_as_device_url(self):
        save_global_config(
            {"public": {"web_url": "https://xagent.example.com", "device_url": ""}},
            root=self.root,
        )
        self.assertEqual(
            resolve_device_public_url(agent_config=self.work_cfg, config_dir=self.work_dir, root=self.root),
            "ws://127.0.0.1:8010",
        )


class TrustedAdminOriginTests(unittest.TestCase):
    def test_origin_checks_with_reverse_proxy_and_public_web_url(self):
        cfg = validate_global_config({
            "public": {
                "web_url": "https://xagent.example.com",
                "trusted_proxies": ["127.0.0.1", "::1"],
            }
        })
        # Same host always allowed
        self.assertTrue(
            is_trusted_admin_origin("https://xagent.example.com", request_hostname="xagent.example.com", global_config=cfg)
        )
        # Proxy rewrote Host to 127.0.0.1, but Origin matches configured public.web_url
        self.assertTrue(
            is_trusted_admin_origin("https://xagent.example.com", request_hostname="127.0.0.1", global_config=cfg)
        )
        # Scheme mismatch against public.web_url is rejected
        self.assertFalse(
            is_trusted_admin_origin("http://xagent.example.com", request_hostname="127.0.0.1", global_config=cfg)
        )
        # Trusted proxy sending X-Forwarded-Host is allowed
        self.assertTrue(
            is_trusted_admin_origin(
                "https://alt.example.com",
                request_hostname="127.0.0.1",
                client_host="127.0.0.1",
                forwarded_host="alt.example.com",
                global_config=cfg,
            )
        )
        # Untrusted remote IP spoofing X-Forwarded-Host is rejected
        self.assertFalse(
            is_trusted_admin_origin(
                "https://alt.example.com",
                request_hostname="127.0.0.1",
                client_host="203.0.113.9",
                forwarded_host="alt.example.com",
                global_config=cfg,
            )
        )
        # Untrusted Origin rejected
        self.assertFalse(
            is_trusted_admin_origin("https://evil.example", request_hostname="127.0.0.1", global_config=cfg)
        )
        self.assertFalse(
            is_trusted_admin_origin("null", request_hostname="127.0.0.1", global_config=cfg)
        )


class GlobalConfigCliTests(unittest.TestCase):
    def test_web_client_helpers_and_cli_use_global_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent_dir = root / "agents" / "work"
            _write_agent(agent_dir, port=8010)
            save_global_config(
                {
                    "web": {"host": "127.0.0.1", "port": 2415},
                    "device_gateway": {"host": "127.0.0.1", "port": 2416},
                    "public": {
                        "web_url": "https://xagent.example.com",
                        "device_url": "https://device.example.com",
                    },
                },
                root=root,
            )

            with patch("xagent.interfaces.cli.web_client.web_client_runtime_root", return_value=root), patch(
                "xagent.interfaces.global_config.management_root", return_value=root
            ):
                self.assertEqual(web_client_config({})["port"], 2415)
                self.assertEqual(web_client_local_url({}), "http://127.0.0.1:2415")
                self.assertEqual(web_client_public_url({}), "https://xagent.example.com")
                self.assertEqual(device_gateway_config()["port"], 2416)

                args = argparse.Namespace(config_dir=str(agent_dir), json_output=True)
                with patch("xagent.interfaces.cli.runtime.running_pid", return_value=9999):
                    with patch("sys.stdout", new_callable=io.StringIO) as out:
                        self.assertEqual(handle_web_status(args), 0)
                status = json.loads(out.getvalue())["web"]
                self.assertEqual(status["url"], "http://127.0.0.1:2415")
                self.assertEqual(status["public_url"], "https://xagent.example.com")
                self.assertEqual(status["device_gateway_url"], "http://127.0.0.1:2416")
                self.assertEqual(status["public_device_url"], "https://device.example.com")

                with patch("xagent.interfaces.cli.runtime.running_pid", return_value=9999), patch(
                    "webbrowser.open", return_value=True
                ) as opener:
                    with patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(handle_web_open(argparse.Namespace(config_dir=str(agent_dir))), 0)
                opener.assert_called_once_with("https://xagent.example.com")

                # CLI `xagent config path|show|validate --global`
                parser = build_parser()
                for action in ("path", "show", "validate"):
                    parsed = parser.parse_args(["config", action, "--global"])
                    with patch("sys.stdout", new_callable=io.StringIO) as cfg_out:
                        self.assertEqual(handle_config(parsed), 0)
                    if action == "path":
                        self.assertEqual(cfg_out.getvalue().strip(), str(global_config_path(root=root)))
                    elif action == "show":
                        self.assertIn("https://device.example.com", cfg_out.getvalue())
                    else:
                        self.assertIn("Global config OK", cfg_out.getvalue())


if __name__ == "__main__":
    unittest.main()
