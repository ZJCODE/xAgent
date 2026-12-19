import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from xagent.core.agent import Agent
from xagent.core.config import AgentConfig
from xagent.core.handlers.message import MessageHandler
from xagent.core.tooling.executor import ToolExecutor
from xagent.core.tooling.manager import ToolManager
from xagent.tools.see_image_tool import create_view_image_tool, see_image_observation
from xagent.utils.image_utils import (
    extract_workspace_image_paths_from_text,
    workspace_blob_url,
)


class _FakeMessageStorage:
    async def add_messages(self, *messages):
        return None


def _write_png(path: Path, rgba: tuple[int, int, int, int] = (0, 0, 0, 0)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes([0, *rgba]))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b""))


class SeeImageToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepts_workspace_relative_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            image = workspace / "assets" / "shot.png"
            _write_png(image)
            tool = create_view_image_tool(workspace_dir=str(workspace))

            result = await tool(path="assets/shot.png")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["type"], "see_image")
            self.assertEqual(result["path"], "assets/shot.png")
            self.assertEqual(result["blob_url"], workspace_blob_url("assets/shot.png"))
            self.assertEqual(result["mime_type"], "image/png")
            self.assertNotIn("I see", see_image_observation(result))
            self.assertIn("assets/shot.png", see_image_observation(result))
            self.assertIn("not a description of contents", see_image_observation(result))

    async def test_rejects_missing_outside_and_non_image(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            (workspace / "notes.txt").write_text("hello", encoding="utf-8")
            outside = Path(tmpdir).parent / "outside.png"
            _write_png(outside)
            tool = create_view_image_tool(workspace_dir=str(workspace))

            (workspace / "pics").mkdir()
            missing = await tool(path="missing.png")
            text_file = await tool(path="notes.txt")
            directory = await tool(path="pics")
            outside_result = await tool(path=str(outside))
            traversal = await tool(path="../outside.png")

            self.assertEqual(missing["status"], "error")
            self.assertEqual(text_file["status"], "error")
            self.assertEqual(directory["status"], "error")
            self.assertEqual(outside_result["status"], "error")
            self.assertEqual(traversal["status"], "error")
            self.assertIn("does not exist", missing["message"])
            self.assertIn("not an image", text_file["message"])
            self.assertIn("not a directory", directory["message"])
            self.assertIn("inside the workspace", outside_result["message"])


class WorkspaceImagePathExtractTests(unittest.TestCase):
    def test_extracts_relative_image_paths_and_ignores_bare_names(self):
        text = "Look at assets/inbound/local/images/shot.png and also chart.png please"

        self.assertEqual(
            extract_workspace_image_paths_from_text(text),
            ["assets/inbound/local/images/shot.png"],
        )

    def test_extracts_markdown_relative_image_path(self):
        self.assertEqual(
            extract_workspace_image_paths_from_text("see ![shot](assets/shots/a.png)"),
            ["assets/shots/a.png"],
        )

    def test_extracts_dot_slash_relative_image_path(self):
        self.assertEqual(
            extract_workspace_image_paths_from_text("open ./assets/shot.png"),
            ["./assets/shot.png"],
        )


class SeeImageInjectTests(unittest.IsolatedAsyncioTestCase):
    async def test_store_user_message_opens_named_workspace_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            image = Path(tmpdir) / "assets" / "shot.png"
            _write_png(image)
            handler = MessageHandler(
                message_storage=_FakeMessageStorage(),
                workspace_dir=tmpdir,
            )
            stored = await handler.store_user_message(
                "please look at assets/shot.png",
                "Joy",
            )

            self.assertTrue(stored.images)
            self.assertEqual(
                stored.images[0].source,
                workspace_blob_url("assets/shot.png"),
            )
            current = MessageHandler._current_message_images(stored, "Joy", workspace_dir=tmpdir)
            self.assertTrue(current[0].startswith("data:image/"))

    async def test_store_user_message_ignores_missing_named_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            handler = MessageHandler(
                message_storage=_FakeMessageStorage(),
                workspace_dir=tmpdir,
            )
            stored = await handler.store_user_message(
                "please look at assets/missing.png",
                "Joy",
            )

            self.assertFalse(stored.images)

    async def test_store_user_message_dedupes_path_and_blob_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            image = Path(tmpdir) / "assets" / "shot.png"
            _write_png(image)
            handler = MessageHandler(
                message_storage=_FakeMessageStorage(),
                workspace_dir=tmpdir,
            )
            stored = await handler.store_user_message(
                f"look at assets/shot.png and {workspace_blob_url('assets/shot.png')}",
                "Joy",
            )

            self.assertEqual(len(stored.images), 1)
            self.assertEqual(stored.images[0].source, workspace_blob_url("assets/shot.png"))

    async def test_executor_queues_see_image_without_user_display(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            image = workspace / "assets" / "shot.png"
            _write_png(image)
            tool = create_view_image_tool(workspace_dir=str(workspace))
            executor = ToolExecutor(
                tool_manager=ToolManager(tools=[tool]),
                message_storage=None,
                client=None,
                workspace_dir=workspace,
            )
            executor.begin_see_image_turn(already_visible=0)

            class Call:
                name = "view_image"
                arguments = '{"path": "assets/shot.png"}'
                id = "call-1"

            tool_message, display_result = await executor.execute_single(Call())

            self.assertIsNone(display_result)
            self.assertIn("Image is now visible to you: assets/shot.png", tool_message["content"])
            self.assertNotIn("login", tool_message["content"])
            self.assertEqual(executor.pending_see_image_paths(), ["assets/shot.png"])

    async def test_executor_per_step_cap_dedupes_and_defers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            for name in ("a.png", "b.png", "c.png", "d.png"):
                _write_png(workspace / "assets" / name)
            tool = create_view_image_tool(workspace_dir=str(workspace))
            executor = ToolExecutor(
                tool_manager=ToolManager(tools=[tool]),
                message_storage=None,
                client=None,
                workspace_dir=workspace,
            )
            executor.begin_see_image_turn(already_visible=5)

            def _call(idx: int, rel: str):
                return type("Call", (), {
                    "name": "view_image",
                    "arguments": json.dumps({"path": rel}),
                    "id": f"call-{idx}",
                })()

            input_messages: list[dict] = []
            calls = [
                _call(1, "assets/a.png"),
                _call(2, "assets/b.png"),
                _call(3, "assets/a.png"),
                _call(4, "assets/c.png"),
                _call(5, "assets/d.png"),
            ]
            await executor.handle_tool_calls(calls, input_messages)

            self.assertEqual(
                executor.pending_see_image_paths(),
                ["assets/b.png", "assets/a.png", "assets/c.png"],
            )
            tool_results = [m["content"] for m in input_messages if m.get("role") == "tool"]
            self.assertEqual(len(tool_results), 5)
            self.assertIn("Image is now visible to you: assets/a.png", tool_results[0])
            self.assertIn("Deferred", tool_results[4])
            self.assertIn("assets/d.png", tool_results[4])

    async def test_executor_surfaces_see_image_error_as_text(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            tool = create_view_image_tool(workspace_dir=str(workspace))
            executor = ToolExecutor(
                tool_manager=ToolManager(tools=[tool]),
                message_storage=None,
                client=None,
                workspace_dir=workspace,
            )
            executor.begin_see_image_turn(already_visible=0)

            class Call:
                name = "view_image"
                arguments = '{"path": "assets/missing.png"}'
                id = "call-1"

            tool_message, display_result = await executor.execute_single(Call())

            self.assertIsNone(display_result)
            self.assertIn("does not exist", tool_message["content"])
            self.assertNotIn("{", tool_message["content"])
            self.assertEqual(executor.pending_see_image_paths(), [])

    def test_apply_see_image_paths_adds_image_url_to_current_task(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            image = Path(tmpdir) / "assets" / "shot.png"
            _write_png(image)
            messages = [
                {
                    "role": "user",
                    "name": AgentConfig.CURRENT_TASK_NAME,
                    "content": "What does the label say?",
                }
            ]
            MessageHandler.apply_see_image_paths(
                messages,
                ["assets/shot.png"],
                workspace_dir=tmpdir,
            )
            content = messages[0]["content"]
            self.assertEqual(content[0]["type"], "text")
            self.assertEqual(content[1]["type"], "image_url")
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/"))

    def test_apply_see_image_paths_sliding_window_preserves_user_images(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            for idx, name in enumerate(("a.png", "b.png", "c.png", "d.png")):
                _write_png(workspace / "assets" / name, (idx * 50, 10, 20, 255))
            messages = [{
                "role": "user",
                "name": AgentConfig.CURRENT_TASK_NAME,
                "content": [
                    {"type": "text", "text": "Compare drafts"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/u1.png"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/u2.png"}},
                ],
            }]
            MessageHandler.apply_see_image_paths(
                messages, ["assets/a.png", "assets/b.png", "assets/c.png"], workspace_dir=workspace,
            )
            MessageHandler.apply_see_image_paths(messages, ["assets/d.png"], workspace_dir=workspace)

            content = messages[0]["content"]
            image_urls = [b["image_url"]["url"] for b in content if b.get("type") == "image_url"]
            text_blocks = [b["text"] for b in content if b.get("type") == "text"]
            self.assertEqual(len(image_urls), 5)
            self.assertEqual(image_urls[:2], ["https://example.com/u1.png", "https://example.com/u2.png"])
            self.assertTrue(any("assets/a.png" in t and "re-opened" in t for t in text_blocks))
            sanitized = MessageHandler.sanitize_input_messages(list(messages))
            self.assertNotIn("_image_slots", sanitized[0])

    def test_apply_see_image_paths_evicts_local_user_before_external_at_five(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            _write_png(workspace / "assets" / "new1.png", (10, 20, 30, 255))
            _write_png(workspace / "assets" / "new2.png", (40, 50, 60, 255))
            messages = [{
                "role": "user",
                "name": AgentConfig.CURRENT_TASK_NAME,
                "content": [
                    {"type": "text", "text": "Five images"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/ext1.png"}},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,LOCAL1"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/ext2.png"}},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,LOCAL2"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/ext3.png"}},
                ],
            }]
            MessageHandler.apply_see_image_paths(messages, ["assets/new1.png"], workspace_dir=workspace)
            urls = [b["image_url"]["url"] for b in messages[0]["content"] if b.get("type") == "image_url"]
            self.assertEqual(len(urls), 5)
            self.assertNotIn("data:image/png;base64,LOCAL1", urls)
            self.assertIn("https://example.com/ext1.png", urls)
            self.assertIn("data:image/png;base64,LOCAL2", urls)

            MessageHandler.apply_see_image_paths(messages, ["assets/new2.png"], workspace_dir=workspace)
            urls2 = [b["image_url"]["url"] for b in messages[0]["content"] if b.get("type") == "image_url"]
            self.assertEqual(len(urls2), 5)
            self.assertIn("data:image/png;base64,LOCAL2", urls2)
            self.assertTrue(any(
                b.get("type") == "text" and "assets/new1.png" in b["text"]
                for b in messages[0]["content"]
            ))

    def test_apply_see_image_paths_refreshes_same_path_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir).resolve()
            draft = workspace / "assets" / "draft.png"
            other = workspace / "assets" / "other.png"
            _write_png(draft, (255, 0, 0, 255))
            _write_png(other, (0, 255, 0, 255))
            messages = [{
                "role": "user",
                "name": AgentConfig.CURRENT_TASK_NAME,
                "content": "Iterate on draft",
            }]
            MessageHandler.apply_see_image_paths(
                messages, ["assets/draft.png", "assets/other.png"], workspace_dir=workspace,
            )
            urls_before = [b["image_url"]["url"] for b in messages[0]["content"] if b.get("type") == "image_url"]
            old_draft_url, other_url = urls_before[0], urls_before[1]

            _write_png(draft, (0, 0, 255, 255))
            MessageHandler.apply_see_image_paths(messages, ["assets/draft.png"], workspace_dir=workspace)
            urls_after = [b["image_url"]["url"] for b in messages[0]["content"] if b.get("type") == "image_url"]

            self.assertEqual(len(urls_after), 2)
            self.assertNotIn(old_draft_url, urls_after)
            self.assertIn(other_url, urls_after)
            self.assertEqual(urls_after[0], other_url)
            self.assertNotEqual(urls_after[1], old_draft_url)


class SeeImageBindingTests(unittest.TestCase):
    def test_agent_binds_view_image_only_when_vision_is_on(self):
        with tempfile.TemporaryDirectory() as vision_dir, tempfile.TemporaryDirectory() as blind_dir:
            with_vision = Agent(client=object(), workspace=vision_dir, supports_vision=True)
            without_vision = Agent(client=object(), workspace=blind_dir, supports_vision=False)

            self.assertIn("view_image", with_vision.tools)
            self.assertNotIn("view_image", without_vision.tools)


if __name__ == "__main__":
    unittest.main()
