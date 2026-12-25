"""(fork) 改名到目标, 被占用时重试. 不依赖别的包: 设置、依赖管理都要用, 放进 ``db`` 会循环导入."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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
