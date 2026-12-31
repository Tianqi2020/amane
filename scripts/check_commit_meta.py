"""(fork, Q575) 提交元数据检查: 作者与提交者都是 ``amane-fork``, 两个时间都是 ``+0000``.

公开仓库里的提交不带个人名字和本地时区. 只查新提交: 上游 (``upstream`` 远端) 的和已经在目标远端上的不算.

- ``python scripts/check_commit_meta.py <rev-list 参数>...``: 查给定范围 (CI 用).
- ``python scripts/check_commit_meta.py --pre-push <远端名>``: 按 pre-push 钩子的标准输入查将要推送的提交.
"""

from __future__ import annotations

import io
import subprocess
import sys

NAME = "amane-fork"
_FORMAT = "%h%x00%an%x00%cn%x00%ad%x00%cd"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def violations(revs: list[str]) -> list[str]:
    """``revs`` 范围里不合格的提交, 每条一行说明 (不回显不合格的名字与时区)."""
    out = _git("log", f"--format={_FORMAT}", "--date=format:%z", *revs)
    found: list[str] = []
    for line in out.splitlines():
        sha, author, committer, authored, committed = line.split("\0")
        wrong = []
        if author != NAME:
            wrong.append("作者名")
        if committer != NAME:
            wrong.append("提交者名")
        if authored != "+0000":
            wrong.append("作者时区")
        if committed != "+0000":
            wrong.append("提交时区")
        if wrong:
            found.append(f"{sha}: {'、'.join(wrong)}")
    return found


def _pushed(remote: str, lines: list[str]) -> list[str]:
    heads = [parts[1] for parts in (line.split() for line in lines) if len(parts) == 4 and set(parts[1]) != {"0"}]
    if not heads:
        return []
    return violations([*heads, "--not", f"--remotes={remote}", "--remotes=upstream"])


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--pre-push":
        found = _pushed(argv[1] if len(argv) > 1 else "origin", sys.stdin.read().splitlines())
    elif argv:
        found = violations(argv)
    else:
        print("用法见文件开头", file=sys.stderr)  # noqa: T201
        return 2
    if not found:
        return 0
    print(f"提交元数据不合格 (要求: 作者与提交者名 {NAME}, 时间 +0000):", file=sys.stderr)  # noqa: T201
    for line in found:
        print(f"  {line}", file=sys.stderr)  # noqa: T201
    print(f"改法: git config user.name {NAME}, 然后用 TZ=UTC 重做这些提交 (--reset-author).", file=sys.stderr)  # noqa: T201
    return 1


if __name__ == "__main__":
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
