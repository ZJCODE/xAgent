import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from xagent.components.message import MessageStorage
from xagent.interfaces.server import AgentHTTPServer
from xagent.schemas import Message, MessageType, RoleType


class FakeMessageStorage:
    def __init__(self, messages=None):
        self._messages = list(messages or [])

    def get_stream_info(self):
        return {"path": "messages.sqlite3"}

    async def get_message_count(self):
        return len(self._messages)

    async def get_messages(self, count: int = 50, offset: int = 0):
        end = len(self._messages) - offset
        if end <= 0:
            return []
        start = max(0, end - count)
        return list(self._messages[start:end])

    async def clear_messages(self):
        return None


class WorkspaceAgent:
    model = "test-model"
    tools = {"run_command": object()}

    def __init__(self, memory_root: Path, workspace_dir: Path, messages=None):
        self.message_storage = FakeMessageStorage(messages=messages)
        self.markdown_memory = SimpleNamespace(root=str(memory_root))
        self.workspace_dir = workspace_dir
        self.system_prompt = "Test agent"


class WorkspaceApiTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, server: AgentHTTPServer):
        transport = httpx.ASGITransport(app=server.app)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    def _server(self, root: Path) -> AgentHTTPServer:
        return self._server_with_messages(root)

    def _server_with_messages(self, root: Path, messages=None) -> AgentHTTPServer:
        memory_root = root / "memory"
        workspace_dir = root / "workspace"
        memory_root.mkdir()
        workspace_dir.mkdir()
        server = AgentHTTPServer(
            agent=WorkspaceAgent(memory_root=memory_root, workspace_dir=workspace_dir, messages=messages),
        )
        server.workspace = root
        server.workspace_dir = workspace_dir
        return server

    async def test_workspace_write_read_search_and_delete_text_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server = self._server(Path(tmpdir))

            async with await self._client(server) as client:
                write_response = await client.put(
                    "/api/workspace/write",
                    json={"path": "notes/today.md", "content": "# Today\n\nworkspace marker"},
                )
                read_response = await client.get("/api/workspace/read", params={"path": "notes/today.md"})
                search_response = await client.get("/api/workspace/search", params={"query": "workspace marker"})
                delete_response = await client.delete(
                    "/api/workspace/delete",
                    params={"path": "notes/today.md"},
                )
                missing_response = await client.get("/api/workspace/read", params={"path": "notes/today.md"})

            self.assertEqual(write_response.status_code, 200)
            self.assertEqual(read_response.status_code, 200)
            self.assertTrue(read_response.json()["text"])
            self.assertIn("workspace marker", read_response.json()["content"])
            self.assertEqual(search_response.status_code, 200)
            self.assertEqual(search_response.json()["results"][0]["path"], "notes/today.md")
            self.assertEqual(delete_response.status_code, 200)
            self.assertEqual(missing_response.status_code, 404)

    async def test_removed_clear_routes_preserve_data(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server = self._server(root)
            workspace_file = server.workspace_dir / "today.md"
            workspace_file.write_text("workspace", encoding="utf-8")
            memory_file = root / "memory" / "daily" / "today.md"
            memory_file.parent.mkdir()
            memory_file.write_text("memory", encoding="utf-8")
            storage = MessageStorage(path=str(root / "messages" / "messages.sqlite3"))
            await storage.add_messages(Message.create("history", role=RoleType.USER, sender_id="alice"))
            server.message_storage = storage
            paths = ("/clear_messages", "/api/memory/clear", "/api/workspace/clear")
            registered = {route.path for route in server.app.routes}
            self.assertTrue(registered.isdisjoint(paths))

            async with await self._client(server) as client:
                for owner in (False, True):
                    server.is_runtime_owner = owner
                    for path in (*paths, "/api/memory/clear?scope=daily"):
                        with self.subTest(owner=owner, path=path):
                            response = await client.post(path)
                            self.assertIn(response.status_code, (404, 405))
                            self.assertEqual(await storage.get_message_count(), 1)
                            self.assertEqual(workspace_file.read_text(encoding="utf-8"), "workspace")
                            self.assertEqual(memory_file.read_text(encoding="utf-8"), "memory")

    async def test_workspace_upload_and_blob_serves_binary_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server = self._server(Path(tmpdir))
            image_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

            async with await self._client(server) as client:
                upload_response = await client.post(
                    "/api/workspace/upload",
                    data={"path": "images/"},
                    files={"file": ("tiny.png", image_bytes, "image/png")},
                )
                read_response = await client.get("/api/workspace/read", params={"path": "images/tiny.png"})
                blob_response = await client.get("/api/workspace/blob", params={"path": "images/tiny.png"})

            self.assertEqual(upload_response.status_code, 200)
            self.assertEqual(upload_response.json()["path"], "images/tiny.png")
            self.assertEqual(read_response.status_code, 200)
            self.assertTrue(read_response.json()["binary"])
            self.assertFalse(read_response.json()["text"])
            self.assertEqual(blob_response.status_code, 200)
            self.assertEqual(blob_response.content, image_bytes)

    async def test_workspace_upload_without_path_uses_web_inbound_image_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server = self._server(Path(tmpdir))
            image_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

            async with await self._client(server) as client:
                upload_response = await client.post(
                    "/api/workspace/upload",
                    files={"file": ("tiny.png", image_bytes, "image/png")},
                )
                payload = upload_response.json()
                blob_response = await client.get("/api/workspace/blob", params={"path": payload["path"]})

            self.assertEqual(upload_response.status_code, 200)
            self.assertTrue(payload["path"].startswith("assets/inbound/web/images/tiny-"))
            self.assertTrue(payload["path"].endswith(".png"))
            self.assertEqual(payload["blob_url"], f"/api/workspace/blob?path={payload['path'].replace('/', '%2F')}")
            self.assertEqual(blob_response.status_code, 200)
            self.assertEqual(blob_response.content, image_bytes)

    async def test_workspace_upload_accepts_non_image_attachment_with_blob_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server = self._server(Path(tmpdir))
            report_bytes = b"name,value\nalpha,1\n"

            async with await self._client(server) as client:
                upload_response = await client.post(
                    "/api/workspace/upload",
                    files={"file": ("report.csv", report_bytes, "text/csv")},
                )
                payload = upload_response.json()
                blob_response = await client.get("/api/workspace/blob", params={"path": payload["path"]})

            self.assertEqual(upload_response.status_code, 200)
            self.assertTrue(payload["path"].startswith("assets/inbound/web/files/report-"))
            self.assertTrue(payload["path"].endswith(".csv"))
            self.assertEqual(payload["blob_url"], f"/api/workspace/blob?path={payload['path'].replace('/', '%2F')}")
            self.assertEqual(blob_response.status_code, 200)
            self.assertEqual(blob_response.content, report_bytes)

    async def test_workspace_path_traversal_is_denied(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "secret.txt").write_text("secret", encoding="utf-8")
            server = self._server(root)

            async with await self._client(server) as client:
                response = await client.get("/api/workspace/read", params={"path": "../secret.txt"})

            self.assertEqual(response.status_code, 403)

    async def test_workspace_symlink_escape_is_denied(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server = self._server(root)
            outside = root / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            (server.workspace_dir / "link.txt").symlink_to(outside)

            async with await self._client(server) as client:
                response = await client.get("/api/workspace/read", params={"path": "link.txt"})

            self.assertEqual(response.status_code, 403)

    async def test_messages_api_returns_image_preview_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            message = Message.create(
                "inspect this",
                role=RoleType.USER,
                sender_id="alice",
                image_source="/api/workspace/blob?path=assets%2Finbound%2Fweb%2Fimages%2Finput.png",
            )
            message.metadata["images"] = [{
                "workspace_path": "assets/inbound/web/images/input.png",
                "blob_url": "/api/workspace/blob?path=assets%2Finbound%2Fweb%2Fimages%2Finput.png",
                "mime_type": "image/png",
            }]
            server = self._server_with_messages(root, messages=[message])

            async with await self._client(server) as client:
                response = await client.get("/api/messages")

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["messages"][0]["image_count"], 1)
            self.assertEqual(payload["messages"][0]["images"][0]["workspace_path"], "assets/inbound/web/images/input.png")

    async def test_workspace_tree_supports_shallow_progressive_directory_loading(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server = self._server(root)
            (server.workspace_dir / "empty_dir").mkdir()
            (server.workspace_dir / "assets" / "images").mkdir(parents=True)
            (server.workspace_dir / "assets" / "images" / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (server.workspace_dir / "readme.md").write_text("# Hello\n", encoding="utf-8")

            async with await self._client(server) as client:
                root_resp = await client.get("/api/workspace/tree", params={"depth": 1})
                assets_resp = await client.get("/api/workspace/tree", params={"path": "assets", "depth": 1})
                images_resp = await client.get("/api/workspace/tree", params={"path": "assets/images", "depth": 1})
                traversal_resp = await client.get("/api/workspace/tree", params={"path": "../memory", "depth": 1})
                missing_resp = await client.get("/api/workspace/tree", params={"path": "nope", "depth": 1})

            self.assertEqual(root_resp.status_code, 200)
            root_entries = {item["name"]: item for item in root_resp.json()["tree"]}
            self.assertEqual(set(root_entries.keys()), {"assets", "empty_dir", "readme.md"})
            self.assertTrue(root_entries["assets"]["has_children"])
            self.assertNotIn("children", root_entries["assets"])
            self.assertFalse(root_entries["empty_dir"]["has_children"])
            self.assertEqual(root_entries["empty_dir"]["children"], [])
            self.assertNotIn("binary", root_entries["readme.md"])

            self.assertEqual(assets_resp.status_code, 200)
            assets_entries = assets_resp.json()["tree"]
            self.assertEqual(len(assets_entries), 1)
            self.assertEqual(assets_entries[0]["path"], "assets/images")
            self.assertTrue(assets_entries[0]["has_children"])
            self.assertNotIn("children", assets_entries[0])

            self.assertEqual(images_resp.status_code, 200)
            images_entries = images_resp.json()["tree"]
            self.assertEqual(len(images_entries), 1)
            self.assertEqual(images_entries[0]["path"], "assets/images/photo.png")

            self.assertEqual(traversal_resp.status_code, 403)
            self.assertEqual(missing_resp.status_code, 404)

    async def test_relationship_file_returns_prose_for_display_and_raw_claims_for_inspection(self):
        from xagent.components.memory import RelationshipCard, RelationshipStore

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server = self._server(root)
            memory_root = root / "memory"
            store = RelationshipStore(str(memory_root / "relationships"))
            path = await store.write_card(RelationshipCard(key="api:alice", claims=[
                {"id": "name", "body": "Call her Alice.", "messages": [1]},
                {"id": "tea", "body": "Prefers tea.", "messages": [2]},
            ]))
            async with await self._client(server) as client:
                response = await client.get("/api/memory/read", params={"path": str(path.relative_to(memory_root))})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["content"], path.read_text())
            self.assertEqual(response.json()["display_body"], "Call her Alice.\n\nPrefers tea.")

    async def test_memory_tree_supports_shallow_progressive_scope_loading(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            server = self._server(root)
            memory_root = root / "memory"
            (memory_root / "daily" / "2026").mkdir(parents=True)
            (memory_root / "daily" / "2026" / "2026-11-30.md").write_text("# Daily\n", encoding="utf-8")
            (memory_root / "notes").mkdir()
            (memory_root / "notes" / "ignored.txt").write_text("hidden")
            (memory_root / "notes" / "linked_dir").symlink_to(memory_root / "daily")
            (memory_root / "notes" / "outside.md").symlink_to(root / "identity.md")
            (memory_root / "unscoped_secret").mkdir()
            (memory_root / "unscoped_secret" / "secret.md").write_text("hidden", encoding="utf-8")

            async with await self._client(server) as client:
                scopes_resp = await client.get("/api/memory/tree", params={"depth": 1})
                daily_resp = await client.get("/api/memory/tree", params={"path": "daily", "depth": 1})
                year_resp = await client.get("/api/memory/tree", params={"path": "daily/2026", "depth": 1})
                unscoped_resp = await client.get("/api/memory/tree", params={"path": "unscoped_secret", "depth": 1})
                traversal_resp = await client.get("/api/memory/tree", params={"path": "../workspace", "depth": 1})

            self.assertEqual(scopes_resp.status_code, 200)
            scopes = {item["name"]: item for item in scopes_resp.json()["tree"]}
            self.assertEqual(set(scopes.keys()), {"daily", "notes"})
            self.assertTrue(scopes["daily"]["has_children"])
            self.assertNotIn("children", scopes["daily"])
            self.assertFalse(scopes["notes"]["has_children"])
            self.assertEqual(scopes["notes"]["children"], [])

            self.assertEqual(daily_resp.status_code, 200)
            daily_entries = daily_resp.json()["tree"]
            self.assertEqual(len(daily_entries), 1)
            self.assertEqual(daily_entries[0]["path"], "daily/2026")
            self.assertTrue(daily_entries[0]["has_children"])
            self.assertNotIn("children", daily_entries[0])

            self.assertEqual(year_resp.status_code, 200)
            year_entries = year_resp.json()["tree"]
            self.assertEqual(len(year_entries), 1)
            self.assertEqual(year_entries[0]["path"], "daily/2026/2026-11-30.md")

            self.assertEqual(unscoped_resp.status_code, 403)
            self.assertEqual(traversal_resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
