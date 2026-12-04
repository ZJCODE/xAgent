"""Shared agent config.yaml loading for CLI modules."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ..base import BaseAgentConfig


def load_agent_config(config_dir: Path, *, require_file: bool) -> dict[str, Any]:
    """Load ``config.yaml`` from an agent runtime directory.

    When ``require_file`` is false, a missing file yields an empty mapping (legacy
    ``channels.load_config_file`` behavior). When true, a missing file raises
    ``FileNotFoundError`` (legacy ``config_editor.load_config`` behavior).
    """
    path = config_dir / BaseAgentConfig.CONFIG_FILENAME
    if not path.is_file():
        if require_file:
            raise FileNotFoundError(f"Config not found: {path}")
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Configuration must be a mapping: {path}")
    return data