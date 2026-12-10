import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from xagent.interfaces.configuration import validate_agent_config
from xagent.tools.image_generation_tool import (
    create_image_generation_tool,
    normalize_image_generation_provider,
)


class FakeImages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class FakeOpenAIClient:
    def __init__(self, response):
        self.images = FakeImages(response)


class FakeHTTPResponse:
    def __init__(self, payload=None, content: bytes = b""):
        self.payload = payload
        self.content = content
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeAsyncHTTPClient:
    def __init__(self, response_payload, image_bytes: bytes = b""):
        self.response_payload = response_payload
        self.image_bytes = image_bytes
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def post(self, url, headers, json):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return FakeHTTPResponse(self.response_payload)

    async def get(self, url):
        self.calls.append({"url": url})
        return FakeHTTPResponse(content=self.image_bytes)


class ImageGenerationToolTests(unittest.IsolatedAsyncioTestCase):
    def test_openai_image_generation_tool_schema_exposes_only_openai_options(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {"provider": "openai"},
                client=FakeOpenAIClient(SimpleNamespace(data=[])),
                workspace_dir=tmpdir,
            )

            properties = set(tool.tool_spec["function"]["parameters"]["properties"])

            self.assertEqual(
                properties,
                {
                    "prompt",
                    "size",
                    "quality",
                    "output_format",
                    "background",
                    "output_compression",
                    "n",
                    "moderation",
                    "complexity",
                },
            )

    def test_qwen_image_generation_tool_schema_exposes_only_qwen_options(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {"provider": "qwen", "api_key": "qwen-key"},
                workspace_dir=tmpdir,
            )

            properties = set(tool.tool_spec["function"]["parameters"]["properties"])

            self.assertEqual(
                properties,
                {
                    "prompt",
                    "size",
                    "n",
                    "seed",
                    "negative_prompt",
                    "prompt_extend",
                    "prompt_extend_mode",
                    "enable_thinking",
                    "watermark",
                },
            )

    def test_normalize_image_generation_provider_aliases(self):
        self.assertEqual(normalize_image_generation_provider("openai_images"), "openai")
        self.assertEqual(normalize_image_generation_provider("qwen_images"), "qwen")
        self.assertEqual(normalize_image_generation_provider("disabled"), "none")
        self.assertEqual(normalize_image_generation_provider("off"), "none")

    def test_create_image_generation_tool_returns_none_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertIsNone(
                create_image_generation_tool(
                    {"provider": "none"},
                    workspace_dir=tmpdir,
                )
            )

    async def test_openai_image_generation_writes_workspace_file(self):
        image_bytes = b"fake image bytes"
        response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    b64_json=base64.b64encode(image_bytes).decode("ascii"),
                    revised_prompt="A refined image prompt.",
                )
            ]
        )
        client = FakeOpenAIClient(response)

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {"provider": "openai", "model": "gpt-image-test"},
                client=client,
                workspace_dir=tmpdir,
            )

            result = await tool(prompt="Draw a crisp product icon", output_format="png")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["type"], "generated_image")
            self.assertEqual(result["model"], "gpt-image-test")
            self.assertEqual(result["revised_prompt"], "A refined image prompt.")
            self.assertTrue(result["image"]["path"].startswith("assets/generated/images/"))
            self.assertIn("/api/workspace/blob?path=assets%2Fgenerated%2Fimages%2F", result["image"]["blob_url"])
            self.assertNotIn("markdown", result["image"])

            written = Path(tmpdir) / result["image"]["path"]
            self.assertEqual(written.read_bytes(), image_bytes)

        call = client.images.calls[0]
        self.assertEqual(call["model"], "gpt-image-test")
        self.assertEqual(call["prompt"], "Draw a crisp product icon")
        self.assertEqual(call["output_format"], "png")

    async def test_openai_image_generation_uses_latest_defaults_and_options(self):
        image_bytes = b"fake image bytes"
        response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    b64_json=base64.b64encode(image_bytes).decode("ascii"),
                    revised_prompt="",
                )
            ]
        )
        client = FakeOpenAIClient(response)

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {"provider": "openai"},
                client=client,
                workspace_dir=tmpdir,
            )

            result = await tool(
                prompt="Draw a fast draft",
                output_format="jpeg",
                output_compression=45,
                moderation="low",
                n=2,
            )

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["model"], "gpt-image-2.6-flare")
            self.assertEqual(result["size"], "auto")
            self.assertEqual(result["quality"], "auto")
            self.assertEqual(result["output_format"], "jpeg")

        call = client.images.calls[0]
        self.assertEqual(call["model"], "gpt-image-2.6-flare")
        self.assertEqual(call["size"], "auto")
        self.assertEqual(call["quality"], "auto")
        self.assertEqual(call["output_format"], "jpeg")
        self.assertEqual(call["output_compression"], 45)
        self.assertEqual(call["moderation"], "low")
        self.assertEqual(call["n"], 2)

    async def test_openai_sdk_sends_new_settings_and_saves_result(self):
        requests = []

        def mock_generation(request):
            self.assertEqual(request.url.path, "/v1/images/generations")
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"created": 1, "data": [{"b64_json": "aW1hZ2U="}]})

        settings = {
            "provider": "openai", "model": "gpt-image-2.6-sunburst", "quality": "xhigh",
            "size": "3840x2160", "background": "transparent", "complexity": "medium",
        }
        validate_agent_config({"provider": {"name": "openai", "model": "test"}, "image_generation": settings})
        async with AsyncOpenAI(
            api_key="test", base_url="https://example.test/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_generation)),
        ) as client:
            with tempfile.TemporaryDirectory() as tmpdir:
                tool = create_image_generation_tool(settings, client=client, workspace_dir=tmpdir)
                result = await tool(prompt="A shop sign", quality="max", complexity="low")
                self.assertEqual((Path(tmpdir) / result["image"]["path"]).read_bytes(), b"image")
        self.assertEqual(requests, [{
            "model": "gpt-image-2.6-sunburst", "prompt": "A shop sign", "size": "3840x2160",
            "quality": "max", "complexity": "low", "background": "transparent", "output_format": "png",
        }])

    async def test_invalid_settings_rejected_at_startup_and_tool_call(self):
        for provider, model, options in (
            ("openai", "gpt-image-2", {"quality": "max"}),
            ("openai", "gpt-image-2.5-flare", {"complexity": "low"}),
            ("openai", "gpt-image-2.6-flare", {"background": "transparent", "output_format": "jpeg"}),
            ("openai", "gpt-image-2.6-flare", {"size": "1025x1024"}),
            ("openai", "gpt-image-2.6-flare", {"size": "3840x1024"}),
            ("openai", "gpt-image-2.6-flare", {"size": "512x512"}),
            ("qwen", "qwen-image-3.0", {"size": "8192*256"}),
            ("qwen", "qwen-image-3.0-pro", {"n": 7}),
            ("qwen", "qwen-image-2.0-pro", {"prompt_extend_mode": "agent"}),
            ("qwen", "qwen-image-2.1-pro", {"negative_prompt": "blur"}),
        ):
            with self.subTest(model=model, options=options), tempfile.TemporaryDirectory() as tmpdir:
                config = {"provider": provider, "model": model, "api_key": "test"}
                with self.assertRaisesRegex(ValueError, "image_generation"):
                    validate_agent_config({
                        "provider": {"name": provider, "model": "test"}, "image_generation": {**config, **options},
                    })
                client = FakeOpenAIClient(None)
                tool = create_image_generation_tool(config, client=client, workspace_dir=tmpdir)
                with patch("xagent.tools.image_generation_tool.httpx.AsyncClient") as http_client:
                    result = await tool(prompt="A sign", **options)
                    self.assertEqual(result["status"], "error")
                    http_client.assert_not_called()
                    self.assertFalse(client.images.calls)

    async def test_qwen_auto_size_depends_on_model(self):
        for model, expected_size in (("qwen-image-3.0-pro", None), ("qwen-image-2.0-pro", "2048*2048")):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as tmpdir:
                client = FakeAsyncHTTPClient({"output": {"results": [{"url": "https://example.test/image.png"}]}})
                settings = {"provider": "qwen", "model": model, "api_key": "test", "n": 6}
                tool = create_image_generation_tool(settings, workspace_dir=tmpdir)
                with patch("xagent.tools.image_generation_tool.httpx.AsyncClient", return_value=client):
                    result = await tool(prompt="A landscape", size="auto")
                self.assertEqual(result["status"], "ok")
                expected = {"n": 6}
                if expected_size:
                    expected["size"] = expected_size
                self.assertEqual(client.calls[0]["json"]["parameters"], expected)
                self.assertEqual(result["model"], model)

    async def test_qwen_image_generation_writes_workspace_file(self):
        image_bytes = b"\x89PNG\r\n\x1a\nfake qwen image bytes"
        response_payload = {
            "request_id": "qwen-request-id",
            "output": {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": [{"image": "https://dashscope-result.example.com/image.png"}],
                        },
                    }
                ]
            },
            "usage": {"width": 2048, "height": 2048, "image_count": 1},
        }
        http_client = FakeAsyncHTTPClient(response_payload, image_bytes=image_bytes)

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {
                    "provider": "qwen",
                    "api_key": "qwen-key",
                    "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                },
                workspace_dir=tmpdir,
            )

            with patch("xagent.tools.image_generation_tool.httpx.AsyncClient", return_value=http_client):
                result = await tool(
                    prompt="Draw a bilingual poster with clean Chinese text",
                    size="2048*2048",
                    n=2,
                    negative_prompt="文字模糊，扭曲",
                    prompt_extend=True,
                    prompt_extend_mode="agent",
                    enable_thinking=False,
                    watermark=False,
                    seed=123,
                )

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["provider"], "qwen")
            self.assertEqual(result["model"], "qwen-image-3.0-pro")
            self.assertEqual(result["size"], "2048*2048")
            self.assertEqual(result["output_format"], "png")
            self.assertEqual(result["request_id"], "qwen-request-id")
            self.assertTrue(result["prompt_extend"])
            self.assertFalse(result["watermark"])
            self.assertEqual(result["negative_prompt"], "文字模糊，扭曲")
            self.assertTrue(result["image"]["path"].startswith("assets/generated/images/"))

            written = Path(tmpdir) / result["image"]["path"]
            self.assertEqual(written.read_bytes(), image_bytes)

        post_call = http_client.calls[0]
        self.assertEqual(
            post_call["url"],
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        )
        self.assertEqual(post_call["headers"]["Authorization"], "Bearer qwen-key")
        self.assertEqual(post_call["json"]["model"], "qwen-image-3.0-pro")
        self.assertEqual(
            post_call["json"]["input"]["messages"][0]["content"][0]["text"],
            "Draw a bilingual poster with clean Chinese text",
        )
        self.assertEqual(
            post_call["json"]["parameters"],
            {
                "size": "2048*2048",
                "n": 2,
                "seed": 123,
                "prompt_extend": True,
                "prompt_extend_mode": "agent",
                "enable_thinking": False,
                "watermark": False,
                "negative_prompt": "文字模糊，扭曲",
            },
        )
        self.assertEqual(http_client.calls[1]["url"], "https://dashscope-result.example.com/image.png")

    async def test_image_generation_rejects_invalid_openai_options(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = create_image_generation_tool(
                {"provider": "openai"},
                client=FakeOpenAIClient(SimpleNamespace(data=[])),
                workspace_dir=tmpdir,
            )

            result = await tool(prompt="Draw a product icon", output_format="gif")

            self.assertEqual(result["status"], "error")
            self.assertIn("output_format", result["message"])

    def test_generated_image_helpers_are_path_first(self):
        from xagent.tools.image_generation_tool import (
            generated_image_attachments,
            generated_image_description,
            is_generated_image_result,
        )

        result = {
            "status": "ok",
            "type": "generated_image",
            "prompt": "a cat",
            "image": {
                "path": "assets/generated/images/cat.png",
                "blob_url": "/api/workspace/blob?path=assets%2Fgenerated%2Fimages%2Fcat.png",
                "mime_type": "image/png",
                "size_bytes": 12,
            },
        }
        self.assertTrue(is_generated_image_result(result))
        description = generated_image_description("generate_image", result)
        self.assertIn("assets/generated/images/cat.png", description)
        self.assertIn("see_image", description)
        self.assertNotIn("data:image", description)
        attachments = generated_image_attachments(result)
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["path"], "assets/generated/images/cat.png")
        self.assertNotIn("content", attachments[0])


if __name__ == "__main__":
    unittest.main()
