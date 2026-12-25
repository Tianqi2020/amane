"""(fork) 图片资源的每日维护: 清掉下载中断留下的临时文件.

挂在备份守护的定时循环上 (``app/backup_janitor.run_backup_cleanup_daily``, 半小时叫一次), 这里自己控制一天只做一遍.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import structlog


if TYPE_CHECKING:
    from ..db.repository import Repository
    from .resource_store import ResourceStore

__all__ = ["PART_STALE_AFTER_S", "daily_image_upkeep", "remove_stale_parts"]

logger = structlog.get_logger()

INTERVAL_S = 24 * 3600.0
PART_STALE_AFTER_S = 24 * 3600.0
"""正在下载的临时文件一直在写 (修改时间很新); 一天没动过的是进程中断留下的."""
_OURS = re.compile(
    r"(?:"
    r"\.[0-9a-f]{32}\.part(?:\.[0-9A-Za-z]{1,5})?"  # 资源库: <名>.<uuid>.part[.扩展名]
    r"|^[0-9a-f]{16,64}(?:\.[0-9A-Za-z]{1,5})?\.[0-9a-f]{8}\.part"  # 整段下载: <目标名>.<8 位>.part
    r"|^[0-9a-f]{32}\.part"  # 用户导入: _import/<uuid>.part
    r")(?:\.[0-9a-f]{8}\.part)?$"  # 前两种上面还可能再套一层整段下载的后缀
)


def _stale_parts(base_dir: Path, older_than: float) -> list[Path]:
    cutoff = time.time() - older_than
    found: list[Path] = []
    for directory, _, files in os.walk(base_dir):  # 读不出的目录 os.walk 自己跳过
        for name in files:
            if ".part" not in name or not _OURS.search(name):
                continue
            path = Path(directory, name)
            try:
                if path.stat().st_mtime < cutoff:
                    found.append(path)
            except OSError:
                continue
    return found


async def remove_stale_parts(store: ResourceStore, *, older_than: float = PART_STALE_AFTER_S) -> list[Path]:
    """删掉 ``resources`` 目录里自己留下的下载临时文件 (本程序命名、放了超过一天、资源表没登记); 返回删掉的."""
    base = store.tree_root("resources")
    if base is None:
        return []
    found = await asyncio.to_thread(_stale_parts, base, older_than)
    registered = await store.registered_paths([p.relative_to(base).as_posix() for p in found])
    removed: list[Path] = []
    size = 0
    for path in found:
        if path.relative_to(base).as_posix() in registered:
            continue
        try:
            bytes_ = path.stat().st_size
            path.unlink()
        except OSError as exc:
            logger.warning("stale download temp not removed", path=str(path), error=str(exc))
            continue
        removed.append(path)
        size += bytes_
    if removed:
        logger.info("stale download temp files removed", count=len(removed), bytes=size)
    return removed


class DailyImageUpkeep:
    def __init__(self, store: ResourceStore, repo: Repository, config: ConfigManager) -> None:
        self._store, self._repo, self._config = store, repo, config
        self._done_at: float | None = None

    async def __call__(self) -> None:
        """到点才做; 出错记日志, 明天再做."""
        now = time.monotonic()
        if self._done_at is not None and now - self._done_at < INTERVAL_S:
            return
        self._done_at = now
        try:
            await remove_stale_parts(self._store)
        except Exception:
            logger.warning("stale download temp cleanup failed", exc_info=True)


def daily_image_upkeep(store: ResourceStore, repo: Repository, config: ConfigManager) -> DailyImageUpkeep:
    return DailyImageUpkeep(store, repo, config)
