"""(fork) 改名到目标, 被占用时重试. 不依赖别的包: 设置、依赖管理都要用, 放进 ``db`` 会循环导入."""

from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path


def replace_with_retry(src: Path, dst: Path) -> None:
    """Windows 上目标被别的程序短暂占用会抛 ``PermissionError``, 重试几次 (同 ``net/http.py``)."""
    for attempt in range(3):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.2)


def write_via_unique_tmp(path: Path, data: bytes) -> None:
    """先写同目录下名字唯一的临时文件再改名到 ``path``: 两处同时写同一个文件时各写各的临时文件, 不会互相踩."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


_STALE_TMP = re.compile(r"^.+\.json\.[a-z0-9_]{8}\.tmp$")
"""本程序唯一临时名的格式: ``<目标>.json.<mkstemp 的 8 位>.tmp``."""


def sweep_stale_tmp(root: Path, *, older_than: float = 86400.0, now: float | None = None) -> int:
    """清掉 ``root`` 与它下一层子目录里残留的唯一临时名 (进程中途崩溃留下的): 只清本程序命名格式、且超过 ``older_than`` 秒
    没动过的. 返回清掉的个数; 删不掉的跳过, 下次启动再试."""
    cutoff = (time.time() if now is None else now) - older_than
    removed = 0
    for path in [*root.glob("*.tmp"), *root.glob("*/*.tmp")]:
        if not _STALE_TMP.match(path.name):
            continue
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
