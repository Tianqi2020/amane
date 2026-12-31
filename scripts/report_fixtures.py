#!/usr/bin/env python3
"""(fork) CI 跑完测试后写明有多少爬虫数据驱动用例因为没有 fixtures 被跳过: 日志告警 + 作业摘要.

用法: python scripts/report_fixtures.py junit.xml. 只报告, 总是成功退出.
"""

from __future__ import annotations

import io
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# 跳过理由里都带这个词 (tests/crawlers/ 与 tests/observability/test_runner.py)
MARK = "amane-testdata"


def count_skips(junit: Path) -> tuple[list[str], int]:
    """返回 (整个跳过的模块, 单条跳过的用例数)."""
    modules: list[str] = []
    cases = 0
    for case in ET.parse(junit).getroot().iter("testcase"):
        for skipped in case.findall("skipped"):
            message = skipped.get("message", "")
            if MARK not in message + (skipped.text or ""):
                continue
            if message == "collection skipped":
                modules.append(case.get("name", ""))
            else:
                cases += 1
    return modules, cases


def describe(modules: list[str], cases: int) -> str:
    """没有跳过时返回空串."""
    if not modules and not cases:
        return ""
    parts = [f"爬虫数据驱动用例 {cases} 条因没有 fixtures 跳过"]
    if modules:
        parts.append(
            f"另有 {len(modules)} 个模块整个跳过 ({', '.join(sorted(modules))}), 里面有多少条要取到 fixtures 才数得出"
        )
    parts.append("取 fixtures 要仓库密钥 FIXTURES_DEPLOY_KEY")
    return "; ".join(parts)


def main(argv: list[str]) -> int:
    junit = Path(argv[1])
    if not junit.is_file():
        return 0
    text = describe(*count_skips(junit))
    if not text:
        return 0
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows runner 默认编码写不出中文
    sys.stdout.write(f"::warning title=爬虫数据驱动用例没有跑::{text}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"**{text}**\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
