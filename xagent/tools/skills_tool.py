"""Built-in tools for on-demand Agent Skills access."""

from __future__ import annotations

import asyncio
from typing import Optional

from xagent.components.skills import SkillsStorageBase
from xagent.utils.tool_decorator import function_tool


def create_read_skill_tool(skills_storage: SkillsStorageBase):
    """Create a tool that reads SKILL.md or another referenced skill file."""

    @function_tool(
        name="read_skill",
        description=(
            "Read SKILL.md or a referenced UTF-8 file from an enabled Agent Skill package. "
            "Select by the catalog description before opening a file. Load SKILL.md to apply "
            "the selected workflow, then read referenced files as needed. Run skill scripts only through run_command."
        ),
        param_descriptions={
            "skill_name": "Exact skill name from the available_skills catalog.",
            "file_path": "Relative path inside the skill directory; defaults to SKILL.md.",
        },
    )
    async def read_skill(skill_name: str, file_path: Optional[str] = "SKILL.md") -> dict:
        return await asyncio.to_thread(skills_storage.read_skill_file, skill_name, file_path or "SKILL.md")

    return read_skill
