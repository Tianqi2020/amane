"""(fork, Q574) 公开仓库守卫: 样例里的时区只用固定的几个, 不写负的固定偏移.

样例时区照着写代码的人的环境随手写, 就会把所在地带进公开仓库. 这里用允许清单而不是禁止清单, 守卫本身不点名任何地区.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("src", "tests", "web/src", "scripts", "docs")
SUFFIXES = {".py", ".ts", ".tsx", ".js", ".json", ".md", ".yml", ".yaml", ".toml"}
ALLOWED_ZONES = {"America/New_York", "Asia/Shanghai", "Asia/Tokyo"}
ZONE = re.compile(r"\b(?:Africa|America|Atlantic|Australia|Europe|Indian|Pacific|Canada|US|Asia)/[A-Z][a-z]+\w*")
NEGATIVE_OFFSET = re.compile(
    r"timedelta\([^()\n]*\bhours\s*=\s*-\s*\d"  # 固定偏移的构造
    r"|T\d\d:\d\d(?::\d\d(?:\.\d+)?)?-\d\d:?\d\d\b"  # ISO 时刻后缀
    r"|[\"' ]-(?:0[1-9]|1[0-2]):?[03]0[\"']"  # 引号里的 git / RFC 偏移
)


def _problems(text: str) -> list[str]:
    found = [zone for zone in ZONE.findall(text) if zone not in ALLOWED_ZONES]
    return found + NEGATIVE_OFFSET.findall(text)


def test_scanner_recognizes_each_form() -> None:
    minus = "-"  # 拼出来, 免得本文件自己命中
    for sample in (
        "Europe" + "/Paris",
        f"timezone(timedelta(hours={minus}7))",
        f"2026-01-02T03:04:05{minus}07:00",
        f'date = "{minus}0700"',
    ):
        assert _problems(sample), sample
    assert not _problems('ZoneInfo("Asia/Tokyo"), "2026-01-02T03:04:05+09:00", "10:00-12:00", timedelta(days=-1)')


def test_tracked_files_use_neutral_zones() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *SCANNED],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    found = [
        f"{name}:{number}"
        for name in listed.split("\0")
        if Path(name).suffix in SUFFIXES and (ROOT / name).is_file()
        for number, line in enumerate((ROOT / name).read_text(encoding="utf-8", errors="replace").splitlines(), 1)
        if _problems(line)
    ]
    assert not found, f"只用 {sorted(ALLOWED_ZONES)} 和非负偏移: {found}"
