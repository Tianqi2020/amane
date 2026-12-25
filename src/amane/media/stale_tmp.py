"""(fork) 写 NFO 时程序被强杀会留下 ``<名>.nfo.<8 位十六进制>.tmp``: 只认这个命名、只删放了一阵的, 别的文件一律不碰."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from pathlib import Path

import structlog

logger = structlog.get_logger()

STALE_AFTER_S = 600.0
"""写一份 NFO 只要几秒; 放了这么久的不会是正在写的."""
_OURS = re.compile(r"\.nfo\.[0-9a-f]{8}\.tmp$", re.IGNORECASE)


def remove_stale_nfo_tmps(directories: Iterable[Path], *, older_than: float = STALE_AFTER_S) -> list[Path]:
    """清掉这些目录 (不递归) 里自己留下的临时文件; 返回删掉的. 目录读不出、删不掉的跳过."""
    removed: list[Path] = []
    cutoff = time.time() - older_than
    for directory in dict.fromkeys(directories):
        try:
            for path in directory.iterdir():
                if _OURS.search(path.name) and path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed.append(path)
        except OSError as exc:
            logger.warning("stale nfo temp cleanup skipped", directory=str(directory), error=str(exc))
    if removed:
        logger.info("stale nfo temp files removed", count=len(removed))
    return removed
