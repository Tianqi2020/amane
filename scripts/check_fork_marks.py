"""(fork, Q379 / Q419) 上游文件里 fork 新增的代码段要有 ``(fork)`` 注释 (``docs/dev/upstream-sync.md``).

对比上游标签, 一段新增 (``git diff -U0`` 的一段) 里或它上面 ``_NEAR`` 行内没有 ``(fork`` 的列出来; 只有 import / 空行的段不算.
``--write`` 在这些段第一行代码前补一行 ``# (fork)`` (跳过字符串内部的行). 默认查演员相关的上游文件.

    uv run python scripts/check_fork_marks.py [--base v0.33.3] [--write] [文件 ...]
"""

from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tokenize

_NEAR = 3
ACTOR_FILES = (
    "src/amane/agent/actor_ops.py",
    "src/amane/aggregate/actor.py",
    "src/amane/api/models/actors.py",
    "src/amane/api/routes/actors.py",
    "src/amane/crawlers/actor",
    "src/amane/db/actor_lookup.py",
    "src/amane/db/actor_person.py",
    "src/amane/db/repos/actor_browse.py",
    "src/amane/handlers/actor_push.py",
    "src/amane/handlers/actor_scrape.py",
    "src/amane/parsing/actor_name.py",
)
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
_SKIP = re.compile(r"^\s*($|from |import |\)|\]|\}|#)")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, check=True, encoding="utf-8").stdout


def _inside_strings(source: str) -> set[int]:
    """起点落在多行字符串内部的行号 (在它前面插注释会改到字符串内容)."""
    inside: set[int] = set()
    opened: list[int] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        name = tokenize.tok_name[token.type]
        if name == "FSTRING_START":
            opened.append(token.start[0])
        elif name == "FSTRING_END":
            inside.update(range(opened.pop() + 1, token.end[0] + 1))
        elif token.type == tokenize.STRING:
            inside.update(range(token.start[0] + 1, token.end[0] + 1))
    return inside


def unmarked(base: str, path: str) -> list[int]:
    """``path`` 里没标的新增段: 要补注释的那一行行号."""
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    lines = source.split("\n")
    inside = _inside_strings(source)
    out: list[int] = []
    for row in _git("diff", "-U0", "--no-renames", base, "--", path).split("\n"):
        if not (hunk := _HUNK.match(row)):
            continue
        start, count = int(hunk[1]), int(hunk[2] or 1)
        block = range(start, start + count)
        if any("(fork" in lines[n - 1] for n in range(max(1, start - _NEAR), start + count)):
            continue
        code = [n for n in block if not _SKIP.match(lines[n - 1]) and n not in inside]
        if code:
            out.append(code[0])
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--base", default="v0.33.3")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    wanted = args.files or list(ACTOR_FILES)
    upstream = set(_git("ls-tree", "-r", "--name-only", args.base, "--", *wanted).split())
    found = 0
    for path in sorted(p for p in _git("ls-files", "--", *wanted).split() if p in upstream and p.endswith(".py")):
        rows = unmarked(args.base, path)
        found += len(rows)
        for number in rows:
            print(f"{path}:{number}: 新增段没有 (fork) 标注")  # noqa: T201  命令行脚本的输出
        if args.write and rows:
            with open(path, encoding="utf-8", newline="") as handle:
                lines = handle.read().split("\n")
            for number in sorted(rows, reverse=True):
                line = lines[number - 1]
                indent = line[: len(line) - len(line.lstrip())]
                lines.insert(number - 1, f"{indent}# (fork)" + ("\r" if line.endswith("\r") else ""))
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write("\n".join(lines))
    print(f"没标的段: {found}")  # noqa: T201
    return 0 if args.write or not found else 1


if __name__ == "__main__":
    sys.exit(main())
