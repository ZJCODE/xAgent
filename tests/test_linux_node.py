"""Exercise the real Node protocol without installing anything on the host."""
import asyncio
import hashlib
import json
import subprocess
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from xagent.integrations.devices.config import DeviceConfig
from xagent.integrations.devices.nodes import BINARIES, node_checksums
from xagent.integrations.devices.service import CallRequest, DeviceService
from xagent.interfaces.server.device_routes import register_device_routes


class ComputerNodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = DeviceService(DeviceConfig(), self.root / "credentials.json")
        self.service.start()
        self.app = FastAPI()
        self.events = AsyncMock()
        register_device_routes(self.app, self.service, on_event=self.events)

    def test_short_installer(self):
        payload = b'#!/bin/sh\n[ "$1" = install ] && cat\n'
        binary = self.root / "binary"
        binary.write_bytes(payload)
        binary.with_suffix(".json").write_text(json.dumps({"sha256": hashlib.sha256(payload).hexdigest()}))
        token = "pair_temp"
        suffix = hashlib.sha256(token.encode()).hexdigest()[:32]

        def tool(name, body):
            path = self.root / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o700)

        tool("id", "echo 1000")
        tool("sudo", 'exec "$@"')
        tool("curl", """[ -z "$CODE" ] || exit 2
if [ "$4" = "$EXPECTED.sha256" ]; then printf '%s' "$SUM"; exit; fi
[ "$6" = "$EXPECTED" ] || exit 2
cat "$SOURCE" > "$5"
""")
        with TestClient(self.app) as client, patch.dict(BINARIES, dict.fromkeys(BINARIES, binary)):
            for platform, system, machine, arch in [
                ("mac", "Darwin", "arm64", "arm64"), ("linux", "Linux", "x86_64", "amd64")
            ]:
                tool("uname", f'if [ "$1" = -s ]; then echo {system}; else echo {machine}; fi')
                url = f"/api/{platform}-node"
                response = client.get(url, headers={"host": "127.0.0.1:8015"})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(token, response.text)

                checksum = client.get(f"{url}/{arch}.sha256").text
                self.assertEqual(checksum, hashlib.sha256(payload).hexdigest())

                def run(*args, base="http://127.0.0.1:8015"):
                    return subprocess.run(
                        ["sh", "-s", base + url, *args], input=response.text, text=True, capture_output=True, timeout=10,
                        env={"HOME": str(self.root), "CODE": token, "SUM": checksum, "MODE": "full", "SOURCE": str(binary), "TMPDIR": str(self.root),
                             "EXPECTED": f"{base}{url}/{arch}", "PATH": f"{self.root}:{os.environ['PATH']}"},
                    )

                result = run()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[-1]), {
                    "url": "ws://127.0.0.1:8015", "token": token, "id": f"{platform}-{suffix}", "mode": "observer",
                })
                result = run("operator", base="https://host/base")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[-1])["mode"], "operator")
                binary.write_bytes(payload + b"echo unexpected")
                self.assertNotEqual(run().returncode, 0)
                if platform == "mac":
                    installed = self.root / ".local/bin/xagent-node"
                    installed.parent.mkdir(parents=True)
                    installed.write_bytes(payload)
                    self.assertEqual(run().returncode, 0)  # Reused even when the download would fail.
                binary.write_bytes(payload)

    def test_download_and_metrics(self):
        binary = self.root / "binary"
        binary.write_bytes(b"test payload")
        binary.with_suffix(".json").write_text(json.dumps({"version":"1.2.3","sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}))
        with TestClient(self.app) as client, patch.dict(BINARIES, {"amd64": binary}, clear=True):
            response = client.get("/api/linux-node/amd64")
            self.assertEqual(response.content, binary.read_bytes())
            self.assertEqual(client.get("/api/linux-node/amd64.sha256").headers["X-XAgent-Node-Version"], "1.2.3")
            self.assertEqual(node_checksums(), {"amd64": hashlib.sha256(response.content).hexdigest()})
            self.assertEqual(client.get("/api/linux-node/other").status_code, 404)
            BINARIES["mac-arm64"] = binary
            self.assertEqual(client.get("/api/mac-node/arm64").content, binary.read_bytes())
            self.assertEqual(client.get("/api/linux-node/mac-arm64").status_code, 404)
            self.assertEqual(client.get("/api/mac-node/amd64").status_code, 404)
            binary.write_bytes(b"corrupt")
            self.assertEqual(client.get("/api/linux-node/amd64").status_code, 503)
            self.assertEqual(client.get("/api/mac-node/arm64.sha256").status_code, 503)
            self.service.credentials.add("linux-test", "secret")
            with client.websocket_connect("/ws/devices/linux-test", headers={"Authorization": "Bearer secret"}) as ws:
                ws.send_json({"type": "register", "device_id": "linux-test", "metadata": {"kind": "linux-node"}})
                self.assertEqual(ws.receive_json(), {"type": "node_ready", "device_id": "linux-test"})
                ws.send_json({"type": "node_metrics", "metrics": {"cpus": 4, "load": 1.0}})
                ws.send_json({"type": "event", "event_type": "test", "event_id": "1", "context": "barrier"})
                for _ in range(100):
                    if self.events.await_count:
                        break
                    time.sleep(0.01)
                self.events.assert_awaited_once()
                row = self.service.list_devices()["devices"][0]
                self.assertEqual(row["metadata"]["metrics"], {"cpus": 4, "load": 1.0})

    def test_mac_permission_refresh_without_reconnection(self):
        self.service.credentials.add("mac-test", "secret")
        with TestClient(self.app) as client:
            with client.websocket_connect("/ws/devices/mac-test", headers={"Authorization": "Bearer secret"}) as ws:
                ws.send_json({"type": "register", "device_id": "mac-test",
                              "metadata": {"kind": "mac-node", "mode": "full", "version": "1.0.0"}})
                self.assertEqual(ws.receive_json(), {"type": "node_ready", "device_id": "mac-test"})
                for allowed in (False, True, False):
                    desktop = {"accessibility": allowed, "screen_recording": allowed, "supported": True}
                    ws.send_json({"type": "node_metrics", "metrics": {"cpus": 4}, "desktop": desktop})
                    for _ in range(100):
                        rows = self.service.list_devices()["devices"]
                        if rows and rows[0]["metadata"].get("desktop") == desktop:
                            break
                        time.sleep(0.01)
                    self.assertEqual(rows[0]["metadata"]["desktop"], desktop)
                    self.assertEqual(rows[0]["metadata"]["version"], "1.0.0")
                self.events.assert_not_awaited()

    @unittest.skipUnless(os.environ.get("XAGENT_NODE_TEST_BINARY"), "build the Go test binary first")
    async def test_live_node(self):
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.app, lifespan="off", log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def stop_server():
            server.should_exit = True
            await task

        self.addAsyncCleanup(stop_server)
        async with asyncio.timeout(20):
            while not server.started:
                await asyncio.sleep(0.01)
            code = self.service.create_pairing()["pairing_code"]
            process = await asyncio.create_subprocess_exec(
                os.environ["XAGENT_NODE_TEST_BINARY"], "-test.run=^TestAgentSession$", cwd=self.root,
                env={**os.environ, "XAGENT_TEST_NODE_URL": f"ws://127.0.0.1:{port}", "XAGENT_TEST_NODE_CODE": code},
            )
            try:
                async def call(capability, **params):
                    response = await self.service.call(CallRequest(
                        device_id="linux-test", capability=capability, params=params,
                    ))
                    self.assertEqual(response["status"], "success", response)
                    return response["data"]

                while "linux-test" not in self.service.devices:
                    self.assertIsNone(process.returncode)
                    await asyncio.sleep(0.01)
                def check_registration():
                    rows = self.service.list_devices(capability="computer")["devices"]
                    self.assertEqual([row["device_id"] for row in rows],
                                     ["linux-test"] if os.environ.get("XAGENT_TEST_MAC_DESKTOP") else [])

                check_registration()
                self.assertFalse(self.service.authenticate("other", "Bearer " + code))
                row = self.service.list_devices()["devices"][0]
                self.assertRegex(row["metadata"]["version"], r"^\d+\.\d+\.\d+$")
                self.assertGreater(row["metadata"]["metrics"]["cpus"], 0)
                self.assertEqual([cap["name"] for cap in row["capabilities"]],
                                 ["shell", "computer"] if os.environ.get("XAGENT_TEST_MAC_DESKTOP") else ["shell"])
                quick = await call("shell", action="exec", command="printf world")
                self.assertEqual(quick["output"], "world")
                self.assertNotIn("job_id", quick)
                job = await call("shell", action="exec", command="printf ok >> marker; sleep 3; cat marker")
                self.assertEqual(job["state"], "running")
                while not self.events.await_count:
                    await asyncio.sleep(0.01)
                old = self.service.devices["linux-test"]
                await old.websocket.close()
                while self.service.devices.get("linux-test", old) is old:
                    await asyncio.sleep(0.01)
                check_registration()
                self.assertEqual((await call("shell", action="status", job_id=job["job_id"]))["output"], "ok")
                await self.service.revoke("linux-test")
                self.assertEqual(await process.wait(), 0)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
