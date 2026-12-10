"""Configurable image generation tool implementations."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
from openai import AsyncOpenAI

from xagent.schemas.attachment import workspace_attachment_from_path
from xagent.utils.tool_decorator import function_tool


logger = logging.getLogger(__name__)

IMAGE_GENERATION_PROVIDER_OPENAI = "openai"
IMAGE_GENERATION_PROVIDER_QWEN = "qwen"
IMAGE_GENERATION_PROVIDER_NONE = "none"
SUPPORTED_IMAGE_GENERATION_PROVIDERS = {
    IMAGE_GENERATION_PROVIDER_OPENAI,
    IMAGE_GENERATION_PROVIDER_QWEN,
    IMAGE_GENERATION_PROVIDER_NONE,
}

DEFAULT_IMAGE_GENERATION_MODEL = "gpt-image-2.6-flare"
DEFAULT_IMAGE_GENERATION_SIZE = "auto"
DEFAULT_IMAGE_GENERATION_QUALITY = "auto"
DEFAULT_IMAGE_GENERATION_FORMAT = "png"
DEFAULT_IMAGE_GENERATION_BACKGROUND = "auto"
DEFAULT_QWEN_IMAGE_GENERATION_MODEL = "qwen-image-3.0-pro"
DEFAULT_QWEN_IMAGE_GENERATION_SIZE = "auto"
IMAGE_GENERATION_OUTPUT_DIR = "assets/generated/images"
QWEN_IMAGE_GENERATION_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
QWEN_IMAGE_GENERATION_TIMEOUT = 300.0
QWEN_API_KEY_ENV_VARS = ("DASHSCOPE_API_KEY", "DASHSCOPE_API_TOKEN", "QWEN_API_KEY", "QWEN_API_TOKEN")
PLACEHOLDER_API_KEYS = {
    "your_api_key",
    "your_api_key_here",
    "your_openai_api_key",
    "your_openai_api_key_here",
    "your_qwen_api_key",
    "your_qwen_api_key_here",
    "your_dashscope_api_key",
    "your_dashscope_api_key_here",
}

IMAGE_GENERATION_TOOL_PARAMETERS = {
    IMAGE_GENERATION_PROVIDER_OPENAI: {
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
    IMAGE_GENERATION_PROVIDER_QWEN: {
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
}


@dataclass(frozen=True)
class ConfiguredImageGenerationProvider:
    """Dispatch image generation calls to the configured provider."""

    provider: str
    config: dict
    client: Optional[AsyncOpenAI]
    workspace_dir: Path

    async def generate(
        self,
        prompt: str,
        size: Optional[str] = None,
        quality: Optional[str] = None,
        output_format: Optional[str] = None,
        background: Optional[str] = None,
        output_compression: Optional[int] = None,
        n: Optional[int] = None,
        seed: Optional[int] = None,
        negative_prompt: Optional[str] = None,
        prompt_extend: Optional[bool] = None,
        watermark: Optional[bool] = None,
        moderation: Optional[str] = None,
        complexity: Optional[str] = None,
        prompt_extend_mode: Optional[str] = None,
        enable_thinking: Optional[bool] = None,
    ) -> dict:
        prompt = prompt.strip()
        if not prompt:
            return _error_response(self.provider, "prompt is required")
        overrides = {
            "size": size,
            "quality": quality,
            "output_format": output_format,
            "background": background,
            "output_compression": output_compression,
            "n": n,
            "seed": seed,
            "negative_prompt": negative_prompt,
            "prompt_extend": prompt_extend,
            "watermark": watermark,
            "moderation": moderation,
            "complexity": complexity,
            "prompt_extend_mode": prompt_extend_mode,
            "enable_thinking": enable_thinking,
        }
        supplied = {key: value for key, value in overrides.items() if value is not None}
        if self.provider not in IMAGE_GENERATION_TOOL_PARAMETERS:
            return _error_response(self.provider, "image generation is disabled")
        unsupported = supplied.keys() - IMAGE_GENERATION_TOOL_PARAMETERS[self.provider]
        if unsupported:
            names = ", ".join(sorted(unsupported))
            return _error_response(self.provider, f"{self.provider} image generation does not support parameter(s): {names}")
        options = {**self.config, **supplied}
        if self.provider == IMAGE_GENERATION_PROVIDER_OPENAI:
            return await self._generate_openai(prompt, options)
        return await self._generate_qwen(prompt, options)

    async def _generate_openai(self, prompt: str, options: dict) -> dict:
        image_client = self.client
        if image_client is None:
            try:
                image_client = AsyncOpenAI()
            except Exception as exception:
                return _error_response(self.provider, f"OpenAI client is not configured: {exception}")

        try:
            params = openai_image_parameters(options)
        except ValueError as exception:
            return _error_response(self.provider, str(exception))
        image_format = params["output_format"]
        # extra_body also works with SDK versions predating the complexity keyword.
        request = dict(params)
        if "complexity" in request:
            request["extra_body"] = {"complexity": request.pop("complexity")}

        try:
            response = await image_client.images.generate(prompt=prompt, **request)
        except Exception as exception:
            logger.warning("OpenAI image generation failed: %s", exception)
            return _error_response(self.provider, str(exception))

        image_responses = _extract_image_responses(response)
        if not image_responses:
            return _error_response(self.provider, "OpenAI response did not contain base64 image data")

        saved_images: list[dict] = []
        revised_prompt = ""
        for image_base64, item_revised_prompt in image_responses:
            try:
                image_bytes = base64.b64decode(image_base64, validate=True)
            except (binascii.Error, ValueError) as exception:
                return _error_response(self.provider, f"OpenAI returned invalid image data: {exception}")
            if item_revised_prompt and not revised_prompt:
                revised_prompt = item_revised_prompt
            saved_images.append(self._save_image_file(image_bytes, image_format))

        return _generated_image_response(
            provider=self.provider,
            prompt=prompt,
            revised_prompt=revised_prompt,
            model=params["model"],
            size=params.get("size"),
            quality=params.get("quality"),
            background=params.get("background"),
            output_format=image_format,
            images=saved_images,
            extra={
                "moderation": params.get("moderation"),
                "complexity": params.get("complexity"),
                "n": params.get("n"),
            },
        )

    async def _generate_qwen(self, prompt: str, options: dict) -> dict:
        api_key = _get_qwen_api_key(self.config)
        if not api_key:
            return _error_response(
                self.provider,
                "Qwen image generation requires image_generation.api_key, provider.api_key, or DASHSCOPE_API_KEY",
            )

        model = str(options.get("model") or DEFAULT_QWEN_IMAGE_GENERATION_MODEL).strip()
        try:
            parameters = qwen_image_parameters(options, model)
        except ValueError as exception:
            return _error_response(self.provider, str(exception))

        payload: dict[str, Any] = {
            "model": model,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"text": prompt}],
                    }
                ]
            },
            "parameters": parameters,
        }
        endpoint = _qwen_image_generation_endpoint(self.config)

        try:
            async with httpx.AsyncClient(timeout=QWEN_IMAGE_GENERATION_TIMEOUT) as http_client:
                response = await http_client.post(
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                response_json = response.json()

                code = str(_field(response_json, "code") or "").strip()
                if code:
                    message = str(_field(response_json, "message", "Qwen image generation failed") or "")
                    return _error_response(self.provider, f"{code}: {message}" if message else code)

                image_urls = _extract_qwen_image_urls(response_json)
                if not image_urls:
                    return _error_response(self.provider, "Qwen response did not contain image URLs")

                saved_images: list[dict] = []
                for image_url in image_urls:
                    image_response = await http_client.get(image_url)
                    image_response.raise_for_status()
                    image_bytes = bytes(image_response.content)
                    image_format = _detect_image_format(image_bytes, fallback="png")
                    saved_images.append(self._save_image_file(image_bytes, image_format))
        except httpx.HTTPStatusError as exception:
            response_text = exception.response.text[:300] if exception.response is not None else str(exception)
            logger.warning("Qwen image generation failed: %s", response_text)
            return _error_response(self.provider, response_text)
        except Exception as exception:
            logger.warning("Qwen image generation failed: %s", exception)
            return _error_response(self.provider, str(exception))

        return _generated_image_response(
            provider=self.provider,
            prompt=prompt,
            revised_prompt=_extract_qwen_revised_prompt(response_json),
            model=model,
            size=parameters.get("size", "auto"),
            quality=None,
            background=None,
            output_format=saved_images[0]["format"],
            images=saved_images,
            extra={
                **parameters,
                "request_id": _field(response_json, "request_id"),
            },
        )

    def _save_image_file(self, image_bytes: bytes, image_format: str) -> dict:
        output_path = self._write_image_file(image_bytes, image_format)
        attachment = workspace_attachment_from_path(output_path, self.workspace_dir)
        return {
            **attachment,
            "format": image_format,
            "mime_type": _mime_type(image_format),
            "bytes": len(image_bytes),
        }

    def _write_image_file(self, image_bytes: bytes, image_format: str) -> Path:
        output_dir = self.workspace_dir / IMAGE_GENERATION_OUTPUT_DIR
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.{_extension(image_format)}"
        output_path = output_dir / filename
        output_path.write_bytes(image_bytes)
        return output_path


def create_image_generation_tool(
    image_generation_config: Optional[dict],
    *,
    client: Optional[AsyncOpenAI] = None,
    workspace_dir: str,
):
    """Create the configured generate_image tool, or return None when disabled."""
    config = image_generation_config or {}
    provider = normalize_image_generation_provider(config.get("provider"))
    if provider == IMAGE_GENERATION_PROVIDER_NONE:
        return None

    image_provider = ConfiguredImageGenerationProvider(
        provider=provider,
        config=config,
        client=client,
        workspace_dir=Path(workspace_dir).expanduser().resolve(),
    )

    exposed_parameters = IMAGE_GENERATION_TOOL_PARAMETERS[provider].copy()
    if provider == IMAGE_GENERATION_PROVIDER_OPENAI:
        model = str(config.get("model") or DEFAULT_IMAGE_GENERATION_MODEL)
        if not _is_openai_26(model):
            exposed_parameters.discard("complexity")
    else:
        model = str(config.get("model") or DEFAULT_QWEN_IMAGE_GENERATION_MODEL).strip().lower()
        if not _supports_qwen_rewrite_modes(model):
            exposed_parameters -= {"prompt_extend_mode", "enable_thinking"}
        if model.startswith("qwen-image-2.1"):
            exposed_parameters.discard("negative_prompt")

    return function_tool(
        exposed_parameters=exposed_parameters,
        name="generate_image",
        description=(
            "Generate an image from a text prompt using the configured image provider "
            "(saved in your workspace; use see_image to inspect it and attach_artifact to share requested images)."
        ),
        param_descriptions={
            "prompt": "Image prompt: subject, style, composition, text, and constraints.",
            "size": "Output dimensions, e.g. 1024x1024 or 1536x1024, or auto.",
            "quality": "Rendering quality: auto, low, medium, high, or on GPT Image 2.5/2.6, xhigh or max.",
            "output_format": "Optional output format: png, jpeg, or webp.",
            "background": "Optional background value such as auto, opaque, or transparent when supported.",
            "output_compression": "Optional JPEG/WebP compression level from 0 to 100.",
            "n": "Optional number of images to generate.",
            "seed": "Optional Qwen seed for more reproducible outputs.",
            "negative_prompt": "Optional Qwen negative prompt describing content to avoid.",
            "prompt_extend": "Optional Qwen prompt rewriting toggle.",
            "complexity": "GPT Image 2.6 planning effort: low, medium, or high.",
            "prompt_extend_mode": "Qwen prompt rewriting mode: direct or agent.",
            "enable_thinking": "Enable reasoning during Qwen prompt rewriting.",
            "watermark": "Optional Qwen watermark toggle.",
            "moderation": "Optional OpenAI moderation strictness such as auto or low.",
        },
    )(image_provider.generate)


def normalize_image_generation_provider(provider: Any) -> str:
    normalized = str(provider or IMAGE_GENERATION_PROVIDER_NONE).strip().lower().replace("-", "_")
    aliases = {
        "off": IMAGE_GENERATION_PROVIDER_NONE,
        "disabled": IMAGE_GENERATION_PROVIDER_NONE,
        "no_image_generation": IMAGE_GENERATION_PROVIDER_NONE,
        "none": IMAGE_GENERATION_PROVIDER_NONE,
        "openai_image_generation": IMAGE_GENERATION_PROVIDER_OPENAI,
        "openai_images": IMAGE_GENERATION_PROVIDER_OPENAI,
        "openai": IMAGE_GENERATION_PROVIDER_OPENAI,
        "qwen_image_generation": IMAGE_GENERATION_PROVIDER_QWEN,
        "qwen_images": IMAGE_GENERATION_PROVIDER_QWEN,
        "dashscope": IMAGE_GENERATION_PROVIDER_QWEN,
        "qwen": IMAGE_GENERATION_PROVIDER_QWEN,
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in SUPPORTED_IMAGE_GENERATION_PROVIDERS:
        raise ValueError(f"Unsupported image generation provider: {provider}")
    return normalized


def is_generated_image_result(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and result.get("status") == "ok"
        and result.get("type") == "generated_image"
        and isinstance(result.get("image"), dict)
        and bool(result["image"].get("path") or result["image"].get("blob_url"))
    )


def generated_image_description(tool_name: str, result: dict) -> str:
    prompt = str(result.get("prompt") or "").strip()
    revised_prompt = str(result.get("revised_prompt") or "").strip()
    paths = _generated_image_paths(result)
    description = f"[Image generated by tool `{tool_name}` in your workspace."
    if len(paths) == 1:
        description += f" Saved path: {paths[0]}."
    elif paths:
        description += f" Saved paths: {', '.join(paths)}."
    if prompt:
        description += f" Prompt: {prompt}."
    if revised_prompt and revised_prompt != prompt:
        description += f" Revised prompt: {revised_prompt}."
    description += " Use see_image to look at it, or attach_artifact to share it."
    return description + "]"


def generated_image_attachments(result: dict) -> list[dict]:
    attachments: list[dict] = []
    images = result.get("images")
    if not isinstance(images, list):
        image = result.get("image")
        images = [image] if isinstance(image, dict) else []
    for image in images:
        if not isinstance(image, dict):
            continue
        path = str(image.get("path") or "").strip()
        blob_url = str(image.get("blob_url") or "").strip()
        if not path and not blob_url:
            continue
        attachments.append({
            "kind": "image",
            "path": path,
            "blob_url": blob_url,
            "mime_type": str(image.get("mime_type") or ""),
            "file_name": Path(path).name if path else "",
            "caption": "",
            "size_bytes": _optional_int(image.get("size_bytes") or image.get("bytes")),
        })
    return [
        {key: value for key, value in attachment.items() if value not in (None, "")}
        for attachment in attachments
    ]


def _generated_image_paths(result: dict) -> list[str]:
    images = result.get("images")
    if isinstance(images, list):
        paths = [str(image.get("path") or "").strip() for image in images if isinstance(image, dict)]
        return [path for path in paths if path]
    path = str(result.get("image", {}).get("path") or "").strip()
    return [path] if path else []


def _optional_int(value: Any) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _generated_image_response(
    *,
    provider: str,
    prompt: str,
    revised_prompt: str,
    model: str,
    size: Any,
    quality: Any,
    background: Any,
    output_format: str,
    images: list[dict],
    extra: Optional[dict[str, Any]] = None,
) -> dict:
    response = {
        "status": "ok",
        "type": "generated_image",
        "provider": provider,
        "prompt": prompt,
        "revised_prompt": revised_prompt,
        "model": model,
        "size": size,
        "quality": quality,
        "background": background,
        "output_format": output_format,
        "image": images[0],
        "images": images,
    }
    if extra:
        response.update({key: value for key, value in extra.items() if value is not None})
    return response


def _extract_image_responses(response: Any) -> list[tuple[str, str]]:
    image_responses: list[tuple[str, str]] = []
    for item in _field(response, "data", []) or []:
        image_base64 = _field(item, "b64_json") or _field(item, "result") or ""
        revised_prompt = _field(item, "revised_prompt") or ""
        if image_base64:
            image_responses.append((str(image_base64), str(revised_prompt or "")))
    return image_responses


def _extract_qwen_image_urls(response: Any) -> list[str]:
    output = _field(response, "output", {}) or {}
    image_urls: list[str] = []

    for choice in _field(output, "choices", []) or []:
        message = _field(choice, "message", {}) or {}
        for item in _field(message, "content", []) or []:
            image_url = _field(item, "image") or _field(item, "url")
            if image_url:
                image_urls.append(str(image_url))

    for item in _field(output, "results", []) or []:
        image_url = _field(item, "url") or _field(item, "image")
        if image_url:
            image_urls.append(str(image_url))

    return image_urls


def _extract_qwen_revised_prompt(response: Any) -> str:
    output = _field(response, "output", {}) or {}
    for item in _field(output, "results", []) or []:
        actual_prompt = _field(item, "actual_prompt")
        if actual_prompt:
            return str(actual_prompt)
    return ""


def _error_response(provider: str, message: str) -> dict:
    return {
        "status": "error",
        "provider": provider,
        "message": message,
    }


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _clean_optional(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _normalize_output_format(value: Any) -> str:
    normalized = str(value or DEFAULT_IMAGE_GENERATION_FORMAT).strip().lower()
    if normalized in {"jpg", "jpeg"}:
        return "jpeg"
    if normalized in {"png", "webp"}:
        return normalized
    raise ValueError("output_format must be one of: png, jpeg, webp")


def _is_openai_26(model: str) -> bool:
    return model.strip().lower().startswith(("gpt-image-2.6-flare", "gpt-image-2.6-sunburst"))


def openai_image_parameters(options: dict) -> dict[str, Any]:
    """Build the Images API parameters used for both config validation and requests."""
    model = str(options.get("model") or DEFAULT_IMAGE_GENERATION_MODEL).strip()
    model_id = model.lower()
    extended_quality = _is_openai_26(model) or model_id.startswith(("gpt-image-2.5-flare", "gpt-image-2.5-sunburst"))
    size = str(options.get("size", DEFAULT_IMAGE_GENERATION_SIZE)).strip().lower()
    if size not in {"auto", "1024x1024", "1024x1536", "1536x1024"}:
        if not (extended_quality or model_id == "gpt-image-2" or model_id.startswith("gpt-image-2-")):
            raise ValueError("size must be auto, 1024x1024, 1024x1536, or 1536x1024 for this model")
        match = re.fullmatch(r"([0-9]{1,4})x([0-9]{1,4})", size)
        if not match:
            raise ValueError("size must be auto or WIDTHxHEIGHT")
        width, height = map(int, match.groups())
        if (
            width % 16 or height % 16
            or max(width, height) > 3840
            or max(width, height) > 3 * min(width, height)
            or not 655_360 <= width * height <= 8_294_400
        ):
            raise ValueError(
                "size requires multiples of 16, at most 3840 per edge, a ratio up to 3:1, and 655360–8294400 pixels"
            )

    qualities = ["auto", "low", "medium", "high"]
    if extended_quality:
        qualities.extend(("xhigh", "max"))
    quality = str(options.get("quality", DEFAULT_IMAGE_GENERATION_QUALITY)).strip().lower()
    if quality not in qualities:
        raise ValueError(f"quality must be one of: {', '.join(qualities)}")
    image_format = _normalize_output_format(options.get("output_format"))
    background = _normalize_openai_background(options.get("background") or DEFAULT_IMAGE_GENERATION_BACKGROUND)
    if background == "transparent" and image_format == "jpeg":
        raise ValueError("transparent background requires png or webp output_format")
    params = {"model": model, "size": size, "quality": quality, "background": background, "output_format": image_format}
    complexity = _clean_optional(options.get("complexity"))
    if complexity:
        if not _is_openai_26(model) or complexity not in {"low", "medium", "high"}:
            raise ValueError("complexity requires GPT Image 2.6 and must be low, medium, or high")
        params["complexity"] = complexity
    compression = _normalize_output_compression(options.get("output_compression"))
    if compression is not None and image_format in {"jpeg", "webp"}:
        params["output_compression"] = compression
    count = _normalize_count(options.get("n"), max_count=10)
    if count is not None:
        params["n"] = count
    moderation = _normalize_openai_moderation(options.get("moderation"))
    if moderation:
        params["moderation"] = moderation
    return params


def _normalize_openai_background(value: Any) -> Optional[str]:
    normalized = _clean_optional(value)
    if normalized is None:
        return None
    normalized = normalized.lower()
    allowed = {"auto", "opaque", "transparent"}
    if normalized in allowed:
        return normalized
    raise ValueError("background must be one of: auto, opaque, transparent")


def _normalize_openai_moderation(value: Any) -> Optional[str]:
    normalized = _clean_optional(value)
    if normalized is None:
        return None
    normalized = normalized.lower()
    allowed = {"auto", "low"}
    if normalized in allowed:
        return normalized
    raise ValueError("moderation must be one of: auto, low")


def _normalize_output_compression(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        compression = int(value)
    except (TypeError, ValueError):
        raise ValueError("output_compression must be an integer from 0 to 100")
    if compression < 0 or compression > 100:
        raise ValueError("output_compression must be an integer from 0 to 100")
    return compression


def _normalize_count(value: Any, *, max_count: int) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"n must be an integer from 1 to {max_count}")
    if count < 1 or count > max_count:
        raise ValueError(f"n must be an integer from 1 to {max_count}")
    return count


def _normalize_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_optional_bool(value: Any) -> Optional[bool]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError("Boolean image generation options must be true or false")


def _normalize_qwen_size(value: Any, *, adaptive: bool) -> str:
    normalized = str(value or DEFAULT_QWEN_IMAGE_GENERATION_SIZE).strip().lower()
    if normalized == "auto":
        return "auto" if adaptive else "2048*2048"
    normalized = normalized.replace("x", "*")
    if "*" not in normalized:
        raise ValueError("Qwen size must be auto or WIDTH*HEIGHT")
    width_text, height_text = normalized.split("*", 1)
    try:
        width = int(width_text.strip())
        height = int(height_text.strip())
    except ValueError:
        raise ValueError("Qwen size must be auto or WIDTH*HEIGHT")
    if width <= 0 or height <= 0:
        raise ValueError("Qwen size width and height must be positive")
    if adaptive and max(width, height) > 8 * min(width, height):
        raise ValueError("Qwen size aspect ratio must be between 1:8 and 8:1")
    total_pixels = width * height
    if total_pixels < 512 * 512 or total_pixels > 2048 * 2048:
        raise ValueError("Qwen size total pixels must be between 512*512 and 2048*2048")
    return f"{width}*{height}"


def _supports_qwen_rewrite_modes(model: str) -> bool:
    return model.strip().lower().startswith(("qwen-image-2.1", "qwen-image-3.0"))


def qwen_image_parameters(options: dict, model: str) -> dict[str, Any]:
    """Build synchronous DashScope parameters for the selected Qwen Image model."""
    adaptive = _supports_qwen_rewrite_modes(model)
    size = _normalize_qwen_size(options.get("size"), adaptive=adaptive)
    max_count = 6 if adaptive or model.lower().startswith("qwen-image-2.0") else 1
    count = _normalize_count(options.get("n"), max_count=max_count)
    params = {
        "n": count,
        "seed": _normalize_qwen_seed(options.get("seed")),
        "watermark": _normalize_optional_bool(options.get("watermark")),
        "prompt_extend": _normalize_optional_bool(options.get("prompt_extend")),
        "negative_prompt": _clean_optional(options.get("negative_prompt")),
        "prompt_extend_mode": _clean_optional(options.get("prompt_extend_mode")),
        "enable_thinking": _normalize_optional_bool(options.get("enable_thinking")),
    }
    if size != "auto":
        params["size"] = size
    if model.lower().startswith("qwen-image-2.1") and params["negative_prompt"]:
        raise ValueError("negative_prompt is unsupported for Qwen Image 2.1")
    if params["prompt_extend_mode"] is not None or params["enable_thinking"] is not None:
        if not adaptive:
            raise ValueError("prompt_extend_mode and enable_thinking require Qwen Image 2.1 or 3.0")
        if params["prompt_extend_mode"] not in {None, "agent", "direct"}:
            raise ValueError("prompt_extend_mode must be agent or direct")
    return {key: value for key, value in params.items() if value is not None}


def _normalize_qwen_seed(value: Any) -> Optional[int]:
    seed = _normalize_int(value)
    if seed is None:
        return None
    if seed < 0 or seed > 2147483647:
        raise ValueError("seed must be an integer from 0 to 2147483647")
    return seed


def _get_qwen_api_key(config: dict) -> str:
    configured_key = str(config.get("api_key") or "").strip()
    if configured_key and not _is_placeholder_api_key(configured_key):
        return configured_key
    for env_name in QWEN_API_KEY_ENV_VARS:
        env_value = os.getenv(env_name, "").strip()
        if env_value:
            return env_value
    return ""


def _is_placeholder_api_key(api_key: str) -> bool:
    normalized = api_key.strip().lower()
    return not normalized or normalized in PLACEHOLDER_API_KEYS


def _qwen_image_generation_endpoint(config: dict) -> str:
    configured_endpoint = str(config.get("endpoint") or config.get("base_url") or "").strip().rstrip("/")
    if not configured_endpoint:
        return QWEN_IMAGE_GENERATION_ENDPOINT
    if configured_endpoint.endswith("/services/aigc/multimodal-generation/generation"):
        return configured_endpoint
    if configured_endpoint.endswith("/compatible-mode/v1"):
        root = configured_endpoint[: -len("/compatible-mode/v1")]
        return f"{root}/api/v1/services/aigc/multimodal-generation/generation"
    if configured_endpoint.endswith("/api/v1"):
        return f"{configured_endpoint}/services/aigc/multimodal-generation/generation"
    return f"{configured_endpoint}/api/v1/services/aigc/multimodal-generation/generation"


def _detect_image_format(image_bytes: bytes, *, fallback: str) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "webp"
    return fallback


def _mime_type(image_format: str) -> str:
    if image_format == "jpeg":
        return "image/jpeg"
    if image_format == "webp":
        return "image/webp"
    return "image/png"


def _extension(image_format: str) -> str:
    if image_format == "jpeg":
        return "jpg"
    if image_format == "webp":
        return "webp"
    return "png"
