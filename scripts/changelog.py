#!/usr/bin/env python3
"""从 CHANGELOG.md 抽出某个版本的 ``##`` 节, 作为 GitHub Release 正文.

正式版缺节即失败. 预发布版本 (``1.0.0-rc1`` / ``1.0.0rc1``) 依次回退到: 自己的节、``1.0.0`` 节、
``Unreleased`` 节、一句占位正文.

用法::

    uv run python scripts/changelog.py extract 0.5.0
    uv run python scripts/changelog.py extract v0.5.0 --file CHANGELOG.md
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CHANGELOG = ROOT / "CHANGELOG.md"

# ``## v0.5.0`` / ``## [0.5.0] - 2026-08-27`` / ``## 0.5.0`` / ``## v0.5.0-rc1``
_H2 = re.compile(r"^##[ \t]+(\S.*?)\s*$")
_PRE_SUFFIX = r"-?(?:alpha|beta|rc|a|b)\.?\d*"
_VERSION_TITLE = re.compile(rf"^\[?v?(\d+\.\d+\.\d+(?:{_PRE_SUFFIX})?)\]?(?:\s+.*)?$", re.IGNORECASE)
_PRERELEASE = re.compile(rf"^(\d+\.\d+\.\d+){_PRE_SUFFIX}$", re.IGNORECASE)
_UNRELEASED_TITLE = re.compile(r"^\[?(?:unreleased|未发布)\]?(?:\s+.*)?$", re.IGNORECASE)


class ChangelogError(Exception):
    """用户可见的失败, CLI 打印到 stderr 并以 1 退出."""


def normalize_version(raw: str) -> str:
    text = raw.strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    return text


def heading_version(title: str) -> str | None:
    match = _VERSION_TITLE.match(title.strip())
    if match is None:
        return None
    return match.group(1)


def split_h2_sections(text: str) -> list[tuple[str, str]]:
    """每项为 ``(标题不含 ##, 整节含标题行)``."""
    sections: list[tuple[str, str]] = []
    current_title: str | None = None
    buf: list[str] = []

    def flush() -> None:
        nonlocal current_title, buf
        if current_title is not None:
            sections.append((current_title, "".join(buf)))
        current_title = None
        buf = []

    for line in text.splitlines(keepends=True):
        match = _H2.match(line.rstrip("\r\n"))
        if match is not None:
            flush()
            current_title = match.group(1).strip()
            buf = [line]
        elif current_title is not None:
            buf.append(line)
    flush()
    return sections


def _body_of(section: str) -> str | None:
    """整节 (去首尾空白); 只有标题行时返回 None."""
    stripped = section.strip()
    rest = stripped.split("\n", 1)
    if len(rest) < 2 or not rest[1].strip():
        return None
    return stripped + "\n"


def _version_key(version: str) -> str:
    """让 ``1.0.0-rc1`` / ``1.0.0-rc.1`` / ``1.0.0RC1`` 视为同一版本."""
    return re.sub(r"[-.]?(?=[a-z])|(?<=[a-z])\.", "", version.lower())


def extract_section(text: str, version: str) -> str:
    want = normalize_version(version)
    if not want:
        raise ChangelogError("版本号为空")
    sections = split_h2_sections(text)
    pre = _PRERELEASE.match(want)
    for title, section in sections:
        found = heading_version(title)
        if found is None or _version_key(found) != _version_key(want):
            continue
        body = _body_of(section)
        if body is not None:
            return body
        if pre is None:
            raise ChangelogError(f"CHANGELOG 中 v{want} 节为空")
    if pre is None:
        raise ChangelogError(f"CHANGELOG 中没有 v{want} 节")
    base = pre.group(1)
    fallbacks = [s for t, s in sections if heading_version(t) == base]
    fallbacks += [s for t, s in sections if _UNRELEASED_TITLE.match(t)]
    for section in fallbacks:
        body = _body_of(section)
        if body is not None:
            return body
    return f"## v{want}\n\n预发布版本, CHANGELOG 暂无对应内容.\n"


def extract_file(path: Path, version: str) -> str:
    if not path.is_file():
        raise ChangelogError(f"缺少 {path.name}")
    return extract_section(path.read_text(encoding="utf-8"), version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    extract = sub.add_parser("extract", help="打印指定版本的 CHANGELOG 节")
    extract.add_argument("version", help="0.5.0 或 v0.5.0")
    extract.add_argument("--file", type=Path, default=DEFAULT_CHANGELOG, help="CHANGELOG 路径")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "extract":
            sys.stdout.write(extract_file(args.file, args.version))
        else:
            raise ChangelogError(f"未知命令: {args.cmd}")
    except ChangelogError as e:
        print(e, file=sys.stderr)  # noqa: T201
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
