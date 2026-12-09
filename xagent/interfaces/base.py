import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

# Third-party imports
import yaml
from anthropic import AsyncAnthropic
from openai import DefaultAsyncHttpxClient
# Local imports
from ..core.agent import Agent
from ..core.config import AgentConfig, BaseAgentConfig
from .configuration import validate_agent_config
from ..core.providers import (
    default_model_max_tokens,
    model_api_uses_anthropic_client,
    model_endpoint_uses_http2,
    normalize_reasoning_config,
    normalize_provider_name,
    provider_is_official_openai,
    provider_model_api,
    provider_supports_vision,
    resolved_provider_name,
    PROVIDER_DEEPSEEK,
)
from ..components import MessageStorage
from ..components.skills import SkillsStorageBase, SkillsStorageLocal
from ..integrations.langfuse import ObservabilityRuntime, create_observability_runtime
from ..integrations.devices.config import DeviceConfig
from ..integrations.devices.service import DeviceService
from ..tools import (
    create_attach_artifact_tool,
    create_device_tool,
    create_image_generation_tool,
    create_read_skill_tool,
    create_schedule_task_tool,
    create_web_fetch_tool,
    create_web_search_tool,
    create_workspace_run_command_tool,
)
from ..tools.image_generation_tool import (
    IMAGE_GENERATION_PROVIDER_NONE,
    IMAGE_GENERATION_PROVIDER_OPENAI,
    IMAGE_GENERATION_PROVIDER_QWEN,
    normalize_image_generation_provider,
)
from ..tools.search_tool import (
    SEARCH_PROVIDER_DEEPSEEK,
    SEARCH_PROVIDER_NONE,
    SEARCH_PROVIDER_OPENAI,
    _get_deepseek_api_key,
    is_placeholder_api_key,
    normalize_search_provider,
)


class BaseAgentRunner:
    """
    Base class for agent runners with common configuration and initialization logic.
    
    This class provides a standardized way to:
    - Load and validate agent configurations from YAML files
    - Initialize agents with tools
    - Manage message databases
    
    Attributes:
        config: Loaded configuration dictionary
        agent: Initialized Agent instance
        message_storage: Optional message storage instance
        config_dir: Directory containing config.yaml and local runtime data
    """
    
    def __init__(
        self, 
        config_dir: Optional[str] = None,
    ):
        """
        Initialize BaseAgentRunner.
        
        Args:
            config_dir: Directory containing config.yaml. If None, uses ~/.xagent
            
        Raises:
            yaml.YAMLError: If configuration file is invalid
        """
        self.logger = logging.getLogger(self.__class__.__name__)
        
        self.config_dir = self._resolve_config_dir(config_dir)
        self.config_path = self.config_dir / BaseAgentConfig.CONFIG_FILENAME
        self.identity_path = self.config_dir / BaseAgentConfig.IDENTITY_FILENAME
        
        # Load and validate configuration
        self.config = self._load_config(self.config_path)
        self.identity = self._load_identity(self.identity_path)
        
        # Local runtime data lives beside config.yaml.
        self.workspace = self.config_dir
        self.workspace_dir = self.workspace / BaseAgentConfig.WORKSPACE_DIRNAME
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir = self.workspace / BaseAgentConfig.SKILLS_DIRNAME
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir = self.workspace / BaseAgentConfig.TASKS_DIRNAME
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.observability = self._initialize_observability(self.config)

        # Initialize components in dependency order
        self.message_storage = self._initialize_message_storage()
        self.skills_storage = self._initialize_skills_storage()
        self.device_service = DeviceService(
            DeviceConfig.model_validate(self.config.get("devices", {})), self.config_dir / ".devices.json",
            workspace=self.workspace_dir,
        )
        self.agent = self._initialize_agent()
        
    def _resolve_config_dir(self, config_dir: Optional[str]) -> Path:
        """Resolve the xAgent runtime directory."""
        raw_dir = config_dir or BaseAgentConfig.DEFAULT_CONFIG_DIR
        return Path(raw_dir).expanduser().resolve()

    def _load_config(self, cfg_path: Path) -> Dict[str, Any]:
        """
        Load YAML configuration file with error handling.
        
        Args:
            cfg_path: Path to config.yaml
            
        Returns:
            Configuration dictionary
            
        Raises:
            yaml.YAMLError: If YAML file is malformed
        """
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {cfg_path}")
        
        try:
            with cfg_path.open("r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
                return self._validate_config(config)
        except yaml.YAMLError as e:
            raise yaml.YAMLError(f"Invalid YAML in config file {cfg_path}: {e}")
    
    _validate_config = staticmethod(validate_agent_config)

    def _load_identity(self, identity_path: Path) -> str:
        """Load config-driven agent identity instructions from identity.md."""
        if not identity_path.is_file():
            raise FileNotFoundError(f"Identity file not found: {identity_path}")
        identity = identity_path.read_text(encoding="utf-8").strip()
        if not identity:
            raise ValueError(f"Identity file is empty: {identity_path}")
        return identity
    
    def _initialize_agent(self) -> Agent:
        """
        Initialize the agent with tools and configuration.
        
        Returns:
            Configured Agent instance
            
        Raises:
            KeyError: If required configuration is missing
            ImportError: If tool cannot be loaded
        """
        agent_cfg = self.config
        
        client = self._initialize_client(agent_cfg)
        tools = self._load_agent_tools(agent_cfg, client=client)

        agent_section = agent_cfg.get("agent") or {}
        voice_channel_cfg = (agent_cfg.get("channels") or {}).get("voice")
        voice_name = (
            voice_channel_cfg.get("voice", AgentConfig.DEFAULT_VOICE)
            if isinstance(voice_channel_cfg, dict)
            else AgentConfig.DEFAULT_VOICE
        )
        provider = agent_cfg["provider"]
        return Agent(
            system_prompt=self.identity,
            model=provider.get("model"),
            provider_name=resolved_provider_name(provider),
            model_api=provider_model_api(provider),
            model_max_tokens=self._get_provider_max_tokens(agent_cfg),
            reasoning=normalize_reasoning_config(provider),
            client=client,
            tools=tools,
            message_storage=self.message_storage,
            workspace=str(self.workspace),
            skills_storage=self.skills_storage,
            observability=self.observability,
            supports_vision=provider_supports_vision(provider),
            voice=voice_name,
            **agent_section,
        )

    def _initialize_observability(self, agent_cfg: Dict[str, Any]) -> ObservabilityRuntime:
        """Build the optional observability runtime."""
        return create_observability_runtime(agent_cfg.get("observability"))

    def _get_provider_max_tokens(self, agent_cfg: Dict[str, Any]) -> int:
        provider_cfg = agent_cfg.get("provider") or {}
        if isinstance(provider_cfg, dict) and provider_cfg.get("max_tokens"):
            return int(provider_cfg["max_tokens"])
        return default_model_max_tokens(resolved_provider_name(provider_cfg) if isinstance(provider_cfg, dict) else "")

    def _initialize_client(self, agent_cfg: Dict[str, Any]) -> Optional[Any]:
        """Build an async model client from optional provider config."""
        provider_cfg = agent_cfg.get("provider") or {}
        if not provider_cfg or not isinstance(provider_cfg, dict):
            return None

        client_kwargs = {key: provider_cfg[key] for key in ("base_url", "api_key") if provider_cfg.get(key)}
        if model_api_uses_anthropic_client(provider_model_api(provider_cfg)):
            return AsyncAnthropic(**client_kwargs)

        if model_endpoint_uses_http2(client_kwargs.get("base_url")):
            client_kwargs["http_client"] = DefaultAsyncHttpxClient(http2=True)
        return self.observability.create_client(client_kwargs)

    def _initialize_search_client(
        self,
        agent_cfg: Dict[str, Any],
        *,
        model_client: Optional[Any],
    ) -> Optional[Any]:
        """Build the client used by provider-native search."""
        search_cfg = agent_cfg.get("search") or {}
        if not isinstance(search_cfg, dict):
            return model_client

        search_provider = normalize_search_provider(search_cfg.get("provider"))
        provider_cfg = agent_cfg.get("provider") or {}
        if search_provider == SEARCH_PROVIDER_OPENAI:
            return self._initialize_openai_feature_client(search_cfg, provider_cfg, model_client=model_client)
        if search_provider == SEARCH_PROVIDER_DEEPSEEK:
            return None
        return model_client

    def _initialize_openai_feature_client(
        self,
        feature_cfg: Dict[str, Any],
        provider_cfg: Any,
        *,
        model_client: Optional[Any],
    ) -> Optional[Any]:
        is_openai_provider = isinstance(provider_cfg, dict) and provider_is_official_openai(provider_cfg)
        api_key = str(feature_cfg.get("api_key") or "").strip()
        if api_key and not is_placeholder_api_key(api_key):
            return self.observability.create_client({"api_key": api_key})

        if is_openai_provider:
            return model_client
        return None

    def _provider_supports_vision(self, agent_cfg: Dict[str, Any]) -> bool:
        provider_cfg = agent_cfg.get("provider") or {}
        if isinstance(provider_cfg, dict):
            return provider_supports_vision(provider_cfg)
        return provider_supports_vision({})

    def _get_search_model(self, agent_cfg: Dict[str, Any]) -> Optional[str]:
        search_cfg = agent_cfg.get("search") or {}
        if isinstance(search_cfg, dict) and search_cfg.get("model"):
            return search_cfg.get("model")

        provider_cfg = agent_cfg.get("provider") or {}
        configured_search_provider = search_cfg.get("provider") if isinstance(search_cfg, dict) else None
        search_provider = normalize_search_provider(configured_search_provider)
        if search_provider == SEARCH_PROVIDER_OPENAI:
            if not isinstance(provider_cfg, dict) or not provider_is_official_openai(provider_cfg):
                return AgentConfig.DEFAULT_MODEL
        if search_provider == SEARCH_PROVIDER_DEEPSEEK:
            return None
        return (provider_cfg.get("model") or None) if isinstance(provider_cfg, dict) else None
    
    @classmethod
    def configured_tool_names(
        cls,
        agent_cfg: Dict[str, Any],
        *,
        supports_vision: Optional[bool] = None,
    ) -> List[str]:
        """Return the canonical list of built-in tool names for a configuration."""
        names = ["run_command", "manage_scheduled_tasks", "attach_artifact", "web_fetch"]
        search = agent_cfg.get("search") or {}
        images = agent_cfg.get("image_generation") or {}
        if isinstance(search, dict) and normalize_search_provider(search.get("provider")) != SEARCH_PROVIDER_NONE:
            names.append("web_search")
        if isinstance(images, dict) and normalize_image_generation_provider(images.get("provider")) != IMAGE_GENERATION_PROVIDER_NONE:
            names.append("generate_image")
        names.extend(["read_skill", "device", "search_memory"])
        names.extend(["search_note", "read_note"])
        vision_enabled = (
            supports_vision
            if supports_vision is not None
            else provider_supports_vision(
                agent_cfg.get("provider") if isinstance(agent_cfg.get("provider"), dict) else {}
            )
        )
        if vision_enabled:
            names.append("see_image")
        return names

    def _load_agent_tools(
        self,
        agent_cfg: Dict[str, Any],
        *,
        client: Optional[Any] = None,
    ) -> List[Any]:
        """Load default built-in tools."""
        if "capabilities" in agent_cfg or "tools" in agent_cfg:
            self.logger.warning("Configured tools are ignored; default built-in tools are loaded automatically.")

        tools = [
            create_workspace_run_command_tool(
                default_working_directory=str(self.workspace_dir),
            ),
            create_schedule_task_tool(
                tasks_dir=str(self.tasks_dir),
            ),
            create_attach_artifact_tool(
                workspace_dir=str(self.workspace_dir),
            ),
            create_web_fetch_tool(self._fetch_config_for_tools(agent_cfg)),
        ]
        search_client = self._initialize_search_client(agent_cfg, model_client=client)
        search_tool = create_web_search_tool(
            self._search_config_for_tools(agent_cfg),
            client=search_client,
            model=self._get_search_model(agent_cfg),
        )
        if search_tool is not None:
            tools.append(search_tool)
        image_generation_client = self._initialize_image_generation_client(agent_cfg, model_client=client)
        image_generation_config = self._image_generation_config_for_tools(agent_cfg)
        image_generation_tool = create_image_generation_tool(
            image_generation_config,
            client=image_generation_client,
            workspace_dir=str(self.workspace_dir),
        )
        if image_generation_tool is not None:
            tools.append(image_generation_tool)
        if getattr(self, "skills_storage", None) is not None:
            tools.append(create_read_skill_tool(self.skills_storage))
        tools.append(create_device_tool(self.device_service))
        return tools

    def _initialize_image_generation_client(
        self,
        agent_cfg: Dict[str, Any],
        *,
        model_client: Optional[Any],
    ) -> Optional[Any]:
        """Build the client used by OpenAI image generation."""
        image_generation_cfg = agent_cfg.get("image_generation") or {}
        if not isinstance(image_generation_cfg, dict):
            return model_client

        image_generation_provider = normalize_image_generation_provider(image_generation_cfg.get("provider"))
        if image_generation_provider != IMAGE_GENERATION_PROVIDER_OPENAI:
            return model_client

        provider_cfg = agent_cfg.get("provider") or {}
        return self._initialize_openai_feature_client(
            image_generation_cfg,
            provider_cfg,
            model_client=model_client,
        )

    def _search_config_for_tools(self, agent_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        search_cfg = agent_cfg.get("search")
        if not isinstance(search_cfg, dict):
            return search_cfg

        search_provider = normalize_search_provider(search_cfg.get("provider"))
        provider_cfg = agent_cfg.get("provider") or {}
        if search_provider == SEARCH_PROVIDER_DEEPSEEK:
            return self._inherit_feature_credentials(search_cfg, provider_cfg, search_provider)
        return search_cfg

    @staticmethod
    def _inherit_feature_credentials(feature: dict, model: dict, provider: str, *, endpoint=None) -> dict:
        if not isinstance(model, dict) or normalize_provider_name(model.get("name")) != provider:
            return feature
        merged = dict(feature)
        if is_placeholder_api_key(str(feature.get("api_key") or "").strip()):
            key = str(model.get("api_key") or "").strip()
            if not is_placeholder_api_key(key):
                merged["api_key"] = key
        base_url = str(model.get("base_url") or "").strip()
        if base_url and not feature.get("base_url") and not endpoint:
            merged["base_url"] = base_url
        return merged

    def _fetch_config_for_tools(self, agent_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Resolve optional DeepSeek credentials for web_fetch L2 fallback."""
        search_cfg = agent_cfg.get("search")
        if isinstance(search_cfg, dict):
            try:
                search_provider = normalize_search_provider(search_cfg.get("provider"))
            except ValueError:
                search_provider = SEARCH_PROVIDER_NONE
            if search_provider == SEARCH_PROVIDER_DEEPSEEK:
                search_key = str(search_cfg.get("api_key") or "").strip()
                if search_key and not is_placeholder_api_key(search_key):
                    fetch_cfg: Dict[str, Any] = {"api_key": search_key}
                    base_url = str(search_cfg.get("base_url") or "").strip()
                    if base_url:
                        fetch_cfg["base_url"] = base_url
                    return fetch_cfg

        provider_cfg = agent_cfg.get("provider")
        if isinstance(provider_cfg, dict) and normalize_provider_name(provider_cfg.get("name")) == PROVIDER_DEEPSEEK:
            provider_key = str(provider_cfg.get("api_key") or "").strip()
            if provider_key and not is_placeholder_api_key(provider_key):
                fetch_cfg = {"api_key": provider_key}
                base_url = str(provider_cfg.get("base_url") or "").strip()
                if base_url:
                    fetch_cfg["base_url"] = base_url
                return fetch_cfg

        env_key = _get_deepseek_api_key({})
        if env_key:
            return {"api_key": env_key}
        return None

    def _image_generation_config_for_tools(self, agent_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        image_generation_cfg = agent_cfg.get("image_generation")
        if not isinstance(image_generation_cfg, dict):
            return image_generation_cfg

        image_generation_provider = normalize_image_generation_provider(image_generation_cfg.get("provider"))
        if image_generation_provider == IMAGE_GENERATION_PROVIDER_QWEN:
            return self._inherit_feature_credentials(
                image_generation_cfg, agent_cfg.get("provider") or {}, image_generation_provider,
                endpoint=image_generation_cfg.get("endpoint"),
            )
        return image_generation_cfg

    def _initialize_message_storage(self) -> MessageStorage:
        """
        Initialize the default message storage backend.

        Subclasses can override `_create_message_storage` to plug in a different
        implementation while keeping the runner lifecycle unchanged.
        """
        return self._create_message_storage()

    def _get_message_storage_path(self) -> Path:
        return self.workspace / BaseAgentConfig.MESSAGE_DIRNAME / BaseAgentConfig.MESSAGE_DB_FILENAME

    def _create_message_storage(self) -> MessageStorage:
        return MessageStorage(path=str(self._get_message_storage_path()))

    def _initialize_skills_storage(self) -> SkillsStorageBase:
        return SkillsStorageLocal(self.skills_dir)
