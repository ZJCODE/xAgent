"""Built-in tools for on-demand Agent Skills access."""

from __future__ import annotations

import asyncio
from typing import Optional

from xagent.components.skills import SkillsStorageBase, SkillsStorageLocal
from xagent.utils.tool_decorator import function_tool


def _file_index(entries: list[dict]) -> list[dict]:
    """Only paths and hierarchy are needed to locate referenced files."""
    return [
        {"path": item["path"], "type": item["type"],
         **({"children": _file_index(item["children"])} if item.get("children") else {})}
        for item in entries
    ]


def create_read_skill_tool(skills_storage: SkillsStorageBase):
    """Create a tool that reads SKILL.md or another referenced skill file."""

    @function_tool(
        name="read_skill", retry_safety="read_only",
        description="Read SKILL.md or a UTF-8 file from an enabled skill.",
        param_descriptions={
            "skill_name": "Exact catalog name.",
            "file_path": "Skill-relative path. Default SKILL.md.",
        },
    )
    async def read_skill(skill_name: str, file_path: Optional[str] = "SKILL.md") -> dict:
        return await asyncio.to_thread(skills_storage.read_skill_file, skill_name, file_path or "SKILL.md")

    def model_result(result):
        if not isinstance(result, dict) or not {"skill", "skill_root", "path", "content", "files"} <= result.keys():
            return result
        # Keep the full document, including front matter. File editor metadata
        # (revision hashes, timestamps, MIME info) stays in the storage API.
        return {
            "skill": {"name": result["skill"]["name"]},
            "skill_root": result["skill_root"],
            "path": result["path"],
            "content": result["content"],
            "files": _file_index(result["files"]),
        }

    if isinstance(skills_storage, SkillsStorageLocal):
        read_skill.model_result = model_result
    return read_skill
