#!/usr/bin/env python3
"""(fork, Q348, Q472) CI 跑完两个平台的测试后核「哪边都没跑到」的用例: 原因要登记过, 条数不能超过登记的上限.

用法: python scripts/check_skips.py <目录> [--limits tests/ci_skip_limits.json]. 目录下是各分片的
``junit-linux-N/junit.xml`` 与 ``junit-windows-N/junit.xml``. 只在一个平台上跳过、另一个平台跑了的不算.
整个模块跳过的记 1 条. 结果写进作业摘要; 超过上限、有没登记的原因或缺一个平台时退出 1.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

LIMITS = Path(__file__).resolve().parents[1] / "tests" / "ci_skip_limits.json"
PLATFORMS = ("linux", "windows")


def nowhere_run(root: Path) -> dict[str, str]:
    """哪个平台都没跑到的用例 → 各平台的跳过理由拼在一起."""
    reasons: dict[str, set[str]] = {}
    ran: set[str] = set()
    for platform in PLATFORMS:
        reports = sorted(root.glob(f"junit-{platform}-*/junit.xml"))
        if not reports:
            raise FileNotFoundError(f"{root} 里没有 {platform} 的测试结果")
        for report in reports:
            for case in ET.parse(report).getroot().iter("testcase"):
                key = f"{case.get('classname', '')}::{case.get('name', '')}"
                skipped = case.find("skipped")
                if skipped is None:
                    ran.add(key)
                else:
                    reasons.setdefault(key, set()).add(f"{skipped.get('message', '')} {skipped.text or ''}")
    return {key: " | ".join(sorted(found)) for key, found in reasons.items() if key not in ran}


def check(skipped: dict[str, str], limits: list[dict[str, str | int]]) -> tuple[list[str], list[str]]:
    """返回 (摘要行, 问题)."""
    counts: Counter[str] = Counter()
    problems: list[str] = []
    for key, reason in sorted(skipped.items()):
        match = next((str(e["match"]) for e in limits if str(e["match"]) in reason), None)
        if match is None:
            problems.append(f"没登记的原因: {key}: {reason[:200]}")
        else:
            counts[match] += 1
    lines = [f"两个平台都没跑到的用例 {len(skipped)} 条"]
    for entry in limits:
        found, limit = counts[str(entry["match"])], int(entry["max"])
        lines.append(f"- {entry['why']}: {found} 条 (上限 {limit})")
        if found > limit:
            problems.append(f"{entry['why']}: {found} 条, 登记上限 {limit}")
    return lines, problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limits", type=Path, default=LIMITS)
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 默认编码写不出中文
    try:
        skipped = nowhere_run(args.root)
    except FileNotFoundError as e:
        sys.stdout.write(f"::error::{e}\n")
        return 1
    lines, problems = check(skipped, json.loads(args.limits.read_text(encoding="utf-8")))
    sys.stdout.write("\n".join(lines) + "\n")
    for problem in problems:
        sys.stdout.write(f"::error title=没跑到的用例超过登记::{problem}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join([*lines, *(f"- **{p}**" for p in problems)]) + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
