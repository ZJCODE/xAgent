"""Validation shared by runtime startup, CLI setup, and Web configuration editing."""
from __future__ import annotations

from typing import Any

from ..core.providers import normalize_model_api, normalize_provider_name, normalize_reasoning_config, resolved_provider_name
from ..integrations.devices.config import DeviceConfig
from ..tools.image_generation_tool import (
    DEFAULT_QWEN_IMAGE_GENERATION_MODEL,
    IMAGE_GENERATION_PROVIDER_OPENAI,
    IMAGE_GENERATION_PROVIDER_QWEN,
    normalize_image_generation_provider,
    openai_image_parameters,
    qwen_image_parameters,
)
from ..tools.search_tool import is_placeholder_api_key, normalize_search_provider


def _validate_keys(config: dict, section: str, allowed: set[str]) -> None:
    unsupported = sorted(set(config) - allowed)
    if unsupported:
        raise ValueError(f"Unsupported {section} key(s): {', '.join(unsupported)}")


def _validate_feature_key(section: str, feature: dict, provider: str, model: dict) -> None:
    names = {"openai": "OpenAI", "deepseek": "DeepSeek", "qwen": "Qwen"}
    if provider not in names or provider == resolved_provider_name(model):
        return
    if is_placeholder_api_key(str(feature.get("api_key") or "").strip()):
        raise ValueError(
            f"{section}.provider '{provider}' requires {section}.api_key when provider is not {names[provider]}"
        )


def validate_agent_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an agent configuration in place."""
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a dictionary")

    _validate_keys(config, "config", {
        "agent",
        "provider",
        "search",
        "image_generation",
        "channels",
        "runtime",
        "observability",
        "web",
        "devices",
    })

    channels_cfg = config.get("channels")
    if channels_cfg is not None and not isinstance(channels_cfg, dict):
        raise ValueError("channels must be a dictionary")
    if isinstance(channels_cfg, dict):
        _validate_keys(channels_cfg, "channels", {"api", "weixin", "feishu", "voice"})
        if "feishu" in channels_cfg:
            from ..integrations.feishu.binding import validate_app_id
            value = channels_cfg["feishu"]
            if not isinstance(value, dict):
                raise ValueError("channels.feishu must be a dictionary")
            _validate_keys(value, "channels.feishu", {"app_id", "brand"})
            validate_app_id(value.get("app_id"))
            if value.get("brand", "feishu") not in ("feishu", "lark"):
                raise ValueError("Invalid channels.feishu.brand")
        voice_cfg = channels_cfg.get("voice")
        if voice_cfg is not None:
            from .voice.config import VoiceChannelConfig

            VoiceChannelConfig.from_dict(voice_cfg)

    web_cfg = config.get("web")
    if web_cfg is not None:
        if not isinstance(web_cfg, dict):
            raise ValueError("web must be a dictionary")
        _validate_keys(web_cfg, "web", {"enabled", "api_url"})
        if "enabled" in web_cfg and not isinstance(web_cfg["enabled"], bool):
            raise ValueError("web.enabled must be a boolean")
        if "api_url" in web_cfg and not isinstance(web_cfg["api_url"], str):
            raise ValueError("web.api_url must be a string")

    runtime_cfg = config.get("runtime")
    if runtime_cfg is not None and not isinstance(runtime_cfg, dict):
        raise ValueError("runtime must be a dictionary")
    if isinstance(runtime_cfg, dict):
        _validate_keys(runtime_cfg, "runtime", {
            "default_channel",
            "heartbeat_enabled",
            "heartbeat_interval_seconds",
        })
        if "default_channel" in runtime_cfg:
            default_channel = runtime_cfg.get("default_channel")
            if default_channel not in {"api", "weixin", "feishu", "voice"}:
                raise ValueError("runtime.default_channel must be one of: api, weixin, feishu, voice")
        if "heartbeat_enabled" in runtime_cfg and not isinstance(runtime_cfg["heartbeat_enabled"], bool):
            raise ValueError("runtime.heartbeat_enabled must be a boolean")
        if "heartbeat_interval_seconds" in runtime_cfg:
            _validate_positive_number(
                runtime_cfg["heartbeat_interval_seconds"],
                "runtime.heartbeat_interval_seconds",
            )

    agent_cfg = config.get("agent")
    if agent_cfg is not None:
        if not isinstance(agent_cfg, dict):
            raise ValueError("agent must be a dictionary")
        _validate_keys(agent_cfg, "agent", {
            "recent_messages",
            "diary_write_batch",
            "max_agent_loops",
            "max_concurrent_tools",
            "subconscious_activity",
            "subconscious_interval_seconds",
            "diary_context_days",
        })
        for key in ("recent_messages", "diary_write_batch", "max_agent_loops", "max_concurrent_tools"):
            if key in agent_cfg:
                _validate_positive_int(agent_cfg[key], f"agent.{key}")
        if "subconscious_activity" in agent_cfg:
            val = agent_cfg["subconscious_activity"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 <= val <= 1):
                raise ValueError(
                    f"agent.subconscious_activity must be a number between 0 and 1, got {val!r}"
                )
        if "subconscious_interval_seconds" in agent_cfg:
            _validate_non_negative_int(agent_cfg["subconscious_interval_seconds"], "agent.subconscious_interval_seconds")
        elif "subconscious_activity" in agent_cfg:
            activity = agent_cfg["subconscious_activity"]
            # Preserve the old probability's cadence (legacy default: 300s).
            heartbeat = (config.get("runtime") or {}).get("heartbeat_interval_seconds", 300)
            agent_cfg["subconscious_interval_seconds"] = max(1, round(float(heartbeat) / activity)) if activity else 0
        agent_cfg.pop("subconscious_activity", None)
        if "diary_context_days" in agent_cfg:
            _validate_non_negative_int(agent_cfg["diary_context_days"], "agent.diary_context_days")
    _validate_observability_config(config.get("observability"))
    if "devices" in config:
        DeviceConfig.model_validate(config["devices"])

    provider_cfg = config.get("provider")
    if not isinstance(provider_cfg, dict) or not provider_cfg:
        raise ValueError("provider is required")

    provider_model = provider_cfg.get("model")
    if not isinstance(provider_model, str) or not provider_model.strip():
        raise ValueError("provider.model is required")
    if "max_tokens" in provider_cfg:
        _validate_positive_int(provider_cfg["max_tokens"], "provider.max_tokens")
    _validate_provider_config(provider_cfg)

    _validate_search_config(config.get("search"), provider_cfg)
    _validate_image_generation_config(config.get("image_generation"), provider_cfg)

    return config


def _validate_observability_config(observability_cfg: dict[str, Any] | None) -> None:
    """Validate optional Langfuse observability configuration."""
    if observability_cfg is None:
        return
    if not isinstance(observability_cfg, dict):
        raise ValueError("observability must be a dictionary")

    _validate_keys(observability_cfg, "observability", {
        "enabled",
        "provider",
        "public_key",
        "secret_key",
        "base_url",
        "sample_rate",
        "debug",
        "tracing_enabled",
        "environment",
        "release",
    })

    if "enabled" in observability_cfg and not isinstance(observability_cfg["enabled"], bool):
        raise ValueError("observability.enabled must be a boolean")
    if not observability_cfg.get("enabled", False):
        return

    provider = observability_cfg.get("provider")
    if not isinstance(provider, str) or provider.strip().lower() != "langfuse":
        raise ValueError("observability.provider must be langfuse")

    for key in ("public_key", "secret_key"):
        value = observability_cfg.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"observability.{key} is required when observability is enabled")

    if "base_url" in observability_cfg:
        base_url = observability_cfg.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("observability.base_url must be a non-empty string")
    if "sample_rate" in observability_cfg:
        sample_rate = observability_cfg.get("sample_rate")
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, (int, float))
            or sample_rate < 0
            or sample_rate > 1
        ):
            raise ValueError("observability.sample_rate must be between 0 and 1")
    for key in ("debug", "tracing_enabled"):
        if key in observability_cfg and not isinstance(observability_cfg[key], bool):
            raise ValueError(f"observability.{key} must be a boolean")
    for key in ("environment", "release"):
        if key not in observability_cfg:
            continue
        value = observability_cfg.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"observability.{key} must be a non-empty string")


def _validate_non_negative_int(value: Any, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _validate_positive_int(value: Any, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _validate_positive_number(value: Any, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{name} must be a positive number")


def _validate_provider_config(provider_cfg: dict[str, Any]) -> None:
    _validate_keys(provider_cfg, "provider", {
        "name",
        "model_api",
        "base_url",
        "api_key",
        "model",
        "max_tokens",
        "reasoning",
        "supports_vision",
    })

    provider_name = normalize_provider_name(provider_cfg.get("name"))
    if "model_api" in provider_cfg:
        normalize_model_api(provider_cfg.get("model_api"))
    if provider_name == "custom" and "model_api" not in provider_cfg:
        raise ValueError("provider.model_api is required when provider.name is custom")
    if provider_name and provider_name != "custom" and "model_api" in provider_cfg:
        raise ValueError("provider.model_api is only supported when provider.name is custom")
    if "supports_vision" in provider_cfg:
        if not isinstance(provider_cfg["supports_vision"], bool):
            raise ValueError("provider.supports_vision must be a boolean")
    reasoning = normalize_reasoning_config(provider_cfg)
    if reasoning is not None:
        provider_cfg["reasoning"] = reasoning.to_dict()


def _validate_search_config(
    search_cfg: dict[str, Any] | None,
    provider_cfg: dict[str, Any],
) -> None:
    """Validate optional search configuration."""
    if search_cfg is None:
        return
    if not isinstance(search_cfg, dict):
        raise ValueError("search must be a dictionary")

    search_provider = normalize_search_provider(search_cfg.get("provider"))
    _validate_feature_key("search", search_cfg, search_provider, provider_cfg)


def _require_choice(key: str, value: str, choices: tuple[str, ...]) -> None:
    if value not in choices:
        raise ValueError(f"image_generation.{key} must be one of: {', '.join(choices)}")


def _validate_image_generation_config(
    image_generation_cfg: dict[str, Any] | None,
    provider_cfg: dict[str, Any],
) -> None:
    """Validate optional image generation configuration."""
    if image_generation_cfg is None:
        return
    if not isinstance(image_generation_cfg, dict):
        raise ValueError("image_generation must be a dictionary")

    _validate_keys(image_generation_cfg, "image_generation", {
        "provider",
        "api_key",
        "base_url",
        "endpoint",
        "model",
        "size",
        "quality",
        "output_format",
        "background",
        "output_compression",
        "moderation",
        "complexity",
        "negative_prompt",
        "prompt_extend",
        "prompt_extend_mode",
        "enable_thinking",
        "watermark",
        "n",
        "seed",
        "style",
    })

    image_generation_provider = normalize_image_generation_provider(image_generation_cfg.get("provider"))
    _validate_feature_key("image_generation", image_generation_cfg, image_generation_provider, provider_cfg)
    if image_generation_provider == IMAGE_GENERATION_PROVIDER_OPENAI:
        unsupported = {"prompt_extend_mode", "enable_thinking"} & image_generation_cfg.keys()
    elif image_generation_provider == IMAGE_GENERATION_PROVIDER_QWEN:
        unsupported = {"complexity"} & image_generation_cfg.keys()
    else:
        unsupported = set()
    if unsupported:
        raise ValueError(f"Unsupported {image_generation_provider} image_generation key(s): {', '.join(sorted(unsupported))}")

    try:
        if image_generation_provider == IMAGE_GENERATION_PROVIDER_OPENAI:
            openai_image_parameters(image_generation_cfg)
        elif image_generation_provider == IMAGE_GENERATION_PROVIDER_QWEN:
            model = str(image_generation_cfg.get("model") or DEFAULT_QWEN_IMAGE_GENERATION_MODEL).strip()
            qwen_image_parameters(image_generation_cfg, model)
    except ValueError as exception:
        raise ValueError(f"image_generation.{exception}") from exception

    if "output_format" in image_generation_cfg:
        value = str(image_generation_cfg["output_format"] or "").strip().lower()
        _require_choice("output_format", value, ("png", "jpg", "jpeg", "webp"))
    if "output_compression" in image_generation_cfg:
        value = image_generation_cfg["output_compression"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 100:
            raise ValueError("image_generation.output_compression must be an integer from 0 to 100")
    if "n" in image_generation_cfg:
        value = image_generation_cfg["n"]
        max_images = 6 if image_generation_provider == IMAGE_GENERATION_PROVIDER_QWEN else 10
        if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > max_images:
            raise ValueError(f"image_generation.n must be an integer from 1 to {max_images}")
    for key in ("prompt_extend", "enable_thinking", "watermark"):
        if key in image_generation_cfg and not isinstance(image_generation_cfg[key], bool):
            raise ValueError(f"image_generation.{key} must be a boolean")
    if "style" in image_generation_cfg and not isinstance(image_generation_cfg["style"], dict):
        raise ValueError("image_generation.style must be a dictionary")
