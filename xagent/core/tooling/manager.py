import asyncio
from typing import Dict, FrozenSet, List, Optional


CHANNEL_INCOMPATIBLE_TOOLS: Dict[str, FrozenSet[str]] = {
    "voice": frozenset({"send_file", "attach_artifact"}),
}


class ToolManager:
    """Manages tool registration and tool spec caching."""

    def __init__(
        self,
        tools: Optional[List] = None,
    ):
        self._tools: dict = {}

        self._tool_specs_cache: Optional[list] = None
        self._cached_names = ()

        self.register_tools(tools or [])

    @property
    def tools(self) -> dict:
        """Registered tools keyed by tool name."""
        return {name: fn for name, fn in self._tools.items() if self._available(fn)}

    @staticmethod
    def _available(fn):
        check = getattr(fn, "is_available", None)
        return check is None or check()

    def register_tools(self, tools: Optional[list]) -> None:
        """Register tool functions. Each must be async and have a ``tool_spec``."""
        for fn in tools or []:
            tool_name = self._tool_spec_name(fn.tool_spec)
            if not asyncio.iscoroutinefunction(fn):
                raise TypeError(f"Tool function '{tool_name}' must be async.")
            if tool_name not in self._tools:
                self._tools[tool_name] = fn

    def get_tool(self, name: str):
        """Look up a tool by name."""
        fn = self._tools.get(name)
        return fn if fn is not None and self._available(fn) else None

    @property
    def cached_tool_specs(self) -> Optional[list]:
        """Returns cached tool specifications, rebuilding only when dirty."""
        names = tuple(self.tools)
        if names != self._cached_names:
            self._tool_specs_cache = [self._tools[name].tool_spec for name in names] or None
            self._cached_names = names
        return self._tool_specs_cache

    def select_tool_names(self, *, channel: Optional[str] = None) -> List[str]:
        excluded = CHANNEL_INCOMPATIBLE_TOOLS.get((channel or "").strip().lower(), frozenset())
        if not excluded:
            return list(self.tools)
        return [name for name in self.tools if name not in excluded]

    def select_tool_specs(self, *, channel: Optional[str] = None) -> Optional[list]:
        specs = self.cached_tool_specs
        if not specs:
            return None
        excluded = CHANNEL_INCOMPATIBLE_TOOLS.get((channel or "").strip().lower(), frozenset())
        if not excluded:
            return specs
        filtered = [spec for spec in specs if self._tool_spec_name(spec) not in excluded]
        return filtered or None

    @staticmethod
    def _tool_spec_name(tool_spec: dict) -> str:
        return tool_spec.get("function", {}).get("name") or tool_spec.get("name")
