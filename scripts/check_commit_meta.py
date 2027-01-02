"""(fork, Q575) 提交元数据检查: 作者与提交者都是 ``amane-fork``, 两个时间都是 ``+0000``, 说明里没有会话链接行与 Claude 署名行.

公开仓库里的提交不带个人名字和本地时区. 只查新提交: 上游 (``upstream`` 远端) 的和已经在目标远端上的不算.

- ``python scripts/check_commit_meta.py <rev-list 参数>...``: 查给定范围 (CI 用).
- ``python scripts/check_commit_meta.py --pre-push <远端名>``: 按 pre-push 钩子的标准输入查将要推送的提交.
"""

from __future__ import annotations

import io
import re
import subprocess
import sys

NAME = "amane-fork"
_FORMAT = "%H%x00%an%x00%cn%x00%ad%x00%cd%x00%B%x01"
_SESSION_LINK = re.compile(r"^\s*Claude-Session:", re.IGNORECASE | re.MULTILINE)
_SIGNATURE = re.compile(
    r"^\s*Co-Authored-By:.*(?:\bClaude\b|@anthropic\.com)|^\W*Generated with \[?Claude\b",
    re.IGNORECASE | re.MULTILINE,
)
KNOWN_EXCEPTIONS: dict[str, str] = {
    "8a7057bf350598c57a41c8f3223ff34e8875803c": "Q575: 已推送的合并提交, 作者与提交时区不对; 随压缩合并留在 main 之外",
    "ce1f071101941419dbf2146a6f9972f7b9b225d0": "Q575: 已推送的提交, 提交时区不对; 随压缩合并留在 main 之外",
    "74e2c02d26ad86e9b2109cd50979845587a319f6": "Q575: 已推送的提交, 提交时区不对; 随压缩合并留在 main 之外",
    "046714320de3d7ec1b6c9719d850c7942ce3f5a1": "Q575: 已推送的提交, 说明里带署名行; 随压缩合并留在 main 之外",
    "1a621561b4f0e87ae4c31e64f5c4254b979bf857": "Q575: 已推送的提交, 说明里带署名行; 随压缩合并留在 main 之外",
}
"""完整 SHA → 原因. 只放行列出的这几个, 别的照查."""


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def violations(revs: list[str]) -> list[str]:
    """``revs`` 范围里不合格的提交, 每条一行说明 (不回显不合格的名字与时区)."""
    out = _git("log", f"--format={_FORMAT}", "--date=format:%z", *revs)
    found: list[str] = []
    for record in out.split("\x01"):
        if not record.strip():
            continue
        sha, author, committer, authored, committed, message = record.lstrip("\n").split("\0")
        if sha in KNOWN_EXCEPTIONS:
            continue
        wrong = []
        if author != NAME:
            wrong.append("作者名")
        if committer != NAME:
            wrong.append("提交者名")
        if authored != "+0000":
            wrong.append("作者时区")
        if committed != "+0000":
            wrong.append("提交时区")
        if _SESSION_LINK.search(message):
            wrong.append("会话链接行")
        if _SIGNATURE.search(message):
            wrong.append("署名行")
        if wrong:
            found.append(f"{sha[:9]}: {'、'.join(wrong)}")
    return found


def tag_violations(sha: str) -> list[str]:
    """注释标签另带标签者名与时间, 提交那一套查不到. 轻量标签和指向上游提交的标签不查."""
    if _git("cat-file", "-t", sha).strip() != "tag":
        return []
    if _git("for-each-ref", "--count=1", f"--contains={sha}^{{commit}}", "refs/remotes/upstream").strip():
        return []
    head, _, message = _git("cat-file", "tag", sha).partition("\n\n")
    wrong = []
    for line in head.splitlines():
        if not line.startswith("tagger "):
            continue
        if not line.startswith(f"tagger {NAME} <"):
            wrong.append("标签者名")
        if not line.endswith(" +0000"):
            wrong.append("标签时区")
    if _SESSION_LINK.search(message):
        wrong.append("会话链接行")
    if _SIGNATURE.search(message):
        wrong.append("署名行")
    return [f"{sha[:9]}: {'、'.join(wrong)}"] if wrong else []


def _pushed(remote: str, lines: list[str]) -> list[str]:
    """标准输入每行: 本地引用、本地 sha、远端引用、远端 sha. 推 main 时只排除目标分支上已有的 (别的远端分支上有不算)."""
    found: list[str] = []
    heads: list[str] = []
    for parts in (line.split() for line in lines):
        if len(parts) != 4 or set(parts[1]) == {"0"}:
            continue
        _, local, target, there = parts
        if target.startswith("refs/tags/"):
            found += tag_violations(local)
        if target == "refs/heads/main" and set(there) != {"0"}:
            found += violations([local, "--not", there, "--remotes=upstream"])
        else:
            heads.append(local)
    if heads:
        found += violations([*heads, "--not", f"--remotes={remote}", "--remotes=upstream"])
    return list(dict.fromkeys(found))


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
    print(  # noqa: T201
        f"改法: git config user.name {NAME}, 然后用 TZ=UTC 重做这些提交 (--reset-author), 说明里删掉会话链接行与署名行.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
