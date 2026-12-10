"""只读清点: 列出目录树里所有 ``.secrets*.json`` (旧版任务目录遗留的明文密钥文件, 台账 Q116).

输出每个文件的路径、大小、修改时间和 JSON 里有值的字段路径; **从不输出任何值**. 不提供删除功能, 清理方式由用户决定.

    uv run python scripts/list_plaintext_secret_files.py DIR [DIR ...] [--summary-only] [--json]
"""

from __future__ import annotations

import argparse
import fnmatch
import io
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PATTERN = ".secrets*.json"


# 与 observability/redact.py 的 _SECRET_KEY_PARTS 一致: 路径里任一段含这些词, 且叶子是非空字符串, 才算密钥字段.
SECRET_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password", "cookie", "credential", "dsn", "proxy")


def _secret_segment(segment: str) -> bool:
    low = segment.lower().replace("-", "_")
    return any(part in low for part in SECRET_KEY_PARTS)


def field_paths(value: Any, prefix: str = "", *, secret_ctx: bool = False) -> list[str]:
    """有非空字符串值、且路径上带密钥类名字的叶子字段路径; 列表元素用 ``[]`` 表示, 不含任何值."""
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            out.extend(field_paths(item, path, secret_ctx=secret_ctx or _secret_segment(str(key))))
        return out
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(field_paths(item, f"{prefix}[]", secret_ctx=secret_ctx))
        return sorted(set(out))
    return [prefix] if secret_ctx and isinstance(value, str) and value else []


def _is_link(path: Path) -> bool:
    """符号链接或 Windows junction 都不进入."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def find_files(root: Path) -> list[Path]:
    found: list[Path] = []
    # 不跟随符号链接 / junction, 避免越出指定目录
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath, d))]
        found.extend(Path(dirpath, n) for n in filenames if fnmatch.fnmatch(n, PATTERN))
    return sorted(found)


def describe(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "size": None, "mtime": None, "fields": []}
    try:
        stat = path.stat()
        info["size"] = stat.st_size
        info["mtime"] = datetime.fromtimestamp(stat.st_mtime, tz=UTC).astimezone().isoformat(timespec="seconds")
    except OSError as exc:
        info["error"] = type(exc).__name__
        return info
    try:
        info["fields"] = field_paths(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        info["error"] = type(exc).__name__  # 只记异常类型, 不带可能含内容的消息
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dirs", nargs="+", type=Path, help="要扫描的目录 (可多个)")
    parser.add_argument("--summary-only", action="store_true", help="只输出每个目录的份数, 不逐个列文件")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK, 中文会乱码

    report: list[dict[str, Any]] = []
    missing = False
    for root in args.dirs:
        if not root.is_dir():
            missing = True
            report.append({"root": str(root), "exists": False, "count": 0, "files": []})
            continue
        files = [describe(p) for p in find_files(root)]
        report.append({"root": str(root), "exists": True, "count": len(files), "files": files})

    if args.json:
        if args.summary_only:
            report = [{**r, "files": []} for r in report]
        print(json.dumps(report, ensure_ascii=False, indent=2))  # noqa: T201
    else:
        for r in report:
            if not r["exists"]:
                print(f"[不存在] {r['root']}")  # noqa: T201
                continue
            print(f"[{r['count']} 份] {r['root']}")  # noqa: T201
            if args.summary_only:
                continue
            for f in r["files"]:
                err = f" 解析失败={f['error']}" if "error" in f else ""
                print(f"  {f['path']}  {f['size']}B  {f['mtime']}{err}")  # noqa: T201
                if f["fields"]:
                    print(f"    字段: {', '.join(f['fields'])}")  # noqa: T201
        print(f"合计 {sum(r['count'] for r in report)} 份")  # noqa: T201
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
