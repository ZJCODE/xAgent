"""Offline diary budget/quality audit and optional live consolidation preview.

Usage:
    # Audit an existing daily diary markdown file (offline, zero model calls):
    python3 -m scripts.evaluate_diary --diary /path/to/memory/daily/2026-12-15.md

    # Audit a built-in synthetic day simulation (offline):
    python3 -m scripts.evaluate_diary

    # Dry-run daily consolidation against a real diary file using configured LLM:
    python3 -m scripts.evaluate_diary --diary /path/to/2026-12-15.md --config /path/to/config.yaml --consolidate
"""

import argparse
import asyncio
from pathlib import Path
import re
import sys

from xagent.core.context.budget import SOFT_TARGETS, estimate
from xagent.core.handlers.memory import MemoryHandler
from xagent.core.journal import JournalLLMService
from xagent.core.providers import diary_reasoning_config, maintenance_reasoning_config
from xagent.utils.credentials import redact_credentials

_SYNTHETIC_DIARY = """## 2026-12-15 09:30

今天早上把状态页的 token 统计功能补齐了，顺手改了几个样式问题。

## 2026-12-15 11:00

午饭前把发布流程走通，但发现文档和配置项还有两处不一致，留到下午一起核对。

## 2026-12-15 21:45

晚上和大家一起复盘了白天的改动，决定以后先做完整测试再提变更。"""


def audit_diary_text(text: str, *, label: str = "diary") -> dict:
    """Measure slice count, length, token footprint, and redaction artifacts."""
    entries = MemoryHandler._split_diary_entries(text)
    tokens = estimate(text)
    budget = SOFT_TARGETS["memory_context"]
    redacted_before = text.count("[redacted]")
    redacted_after = redact_credentials(text).count("[redacted]")
    heading_times = re.findall(r"^##\s+\d{4}-\d{2}-\d{2}(?:\s+(\d{2}:\d{2}))?", text, flags=re.M)
    return {
        "label": label,
        "entries": len(entries),
        "chars": len(text),
        "estimated_tokens": tokens,
        "memory_context_budget": budget,
        "fits_memory_context_budget": tokens <= budget,
        "existing_redacted_placeholders": redacted_before,
        "new_redactions_on_rescan": max(0, redacted_after - redacted_before),
        "timestamps": [t for t in heading_times if t],
    }


def _print_report(report: dict) -> None:
    print(f"=== Diary Audit: {report['label']} ===")
    print(f"Entries:                    {report['entries']}")
    print(f"Characters:                 {report['chars']}")
    print(
        f"Estimated tokens:           {report['estimated_tokens']} "
        f"(memory_context soft budget: {report['memory_context_budget']}, "
        f"fits={report['fits_memory_context_budget']})"
    )
    print(f"Existing [redacted] marks:  {report['existing_redacted_placeholders']}")
    print(f"New redactions on rescan:   {report['new_redactions_on_rescan']}")
    if report["timestamps"]:
        print(f"Slice timestamps:           {', '.join(report['timestamps'])}")


async def _run_live_consolidation(diary_path: Path, config_dir: Path) -> None:
    from xagent.core.runner import BaseAgentRunner

    runner = BaseAgentRunner(config_dir=str(config_dir))
    agent = runner.agent
    raw_text = diary_path.read_text(encoding="utf-8")
    journal_date = diary_path.stem
    before = audit_diary_text(raw_text, label=f"{diary_path.name} (before)")
    _print_report(before)

    llm = JournalLLMService(
        client=agent.client,
        model=agent.model,
        provider_name=agent.provider_name,
        model_api=agent.model_api,
        max_tokens=agent.llm_service.max_tokens,
        reasoning=maintenance_reasoning_config(
            agent.reasoning,
            provider_name=agent.provider_name,
            model=agent.model,
        ),
        consolidation_reasoning=diary_reasoning_config(
            agent.reasoning,
            provider_name=agent.provider_name,
            model=agent.model,
        ),
    )
    consolidated = await llm.consolidate_daily_diary(raw_text, journal_date)
    after = audit_diary_text(f"## {journal_date} 23:59\n\n{consolidated}", label=f"{diary_path.name} (consolidated)")
    print()
    _print_report(after)
    ratio = (len(consolidated) / len(raw_text)) if raw_text else 0.0
    print(f"Compression ratio:          {ratio:.1%}")
    print("\n--- Consolidated Preview ---\n")
    print(consolidated)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit or dry-run consolidate a daily diary file.")
    parser.add_argument("--diary", type=Path, help="Path to a daily diary markdown file (YYYY-MM-DD.md).")
    parser.add_argument("--config-dir", type=Path, help="Agent config directory containing config.yaml (for --consolidate).")
    parser.add_argument("--consolidate", action="store_true", help="Run live consolidation dry-run (does not overwrite file).")
    args = parser.parse_args(argv)

    if args.consolidate:
        if not args.diary or not args.config_dir:
            print("--consolidate requires both --diary and --config-dir", file=sys.stderr)
            return 2
        asyncio.run(_run_live_consolidation(args.diary, args.config_dir))
        return 0

    if args.diary:
        text = args.diary.read_text(encoding="utf-8")
        report = audit_diary_text(text, label=str(args.diary))
    else:
        report = audit_diary_text(_SYNTHETIC_DIARY, label="synthetic-2026-12-15")
    _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
