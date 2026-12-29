"""(fork) 图片资源的每日维护: 清掉下载中断留下的临时文件, 按占位图规则扫一遍库里已存的图.

挂在备份守护的定时循环上 (``app/backup_janitor.run_backup_cleanup_daily``, 半小时叫一次), 这里自己控制一天只做一遍.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from sqlalchemy.exc import SQLAlchemyError

from .image_fallback import queue_image_fallbacks
from .placeholder_auto import AutoReport, auto_adjudicate
from .placeholder_scan import RowInfo, ScanReport, Usage, scan_stored_resources
from .placeholders import size_policy_from_config

if TYPE_CHECKING:
    from ..config.manager import ConfigManager
    from ..db.repository import Repository
    from .resource_store import ResourceStore

__all__ = ["PART_STALE_AFTER_S", "daily_image_upkeep", "remove_stale_parts"]

logger = structlog.get_logger()

INTERVAL_S = 24 * 3600.0
PART_STALE_AFTER_S = 24 * 3600.0
"""正在下载的临时文件一直在写 (修改时间很新); 一天没动过的是进程中断留下的."""
MAX_FILES = 500
MAX_BYTES = 50 * 2**30
"""一次最多删这么多. 下载中断一次只留一两个文件, 开发库攒了几个月是 91 个约 6.5 GB; 远超这个量更可能是目录指错、
时钟不对或命名规则认错了东西, 留给人看."""
_OURS = re.compile(
    r"(?:"
    r"\.[0-9a-f]{32}\.part(?:\.[0-9A-Za-z]{1,5})?"  # 资源库: <名>.<uuid>.part[.扩展名]
    r"|^[0-9a-f]{16,64}(?:\.[0-9A-Za-z]{1,5})?\.[0-9a-f]{8}\.part"  # 整段下载: <目标名>.<8 位>.part
    r"|^[0-9a-f]{32}\.part"  # 用户导入: _import/<uuid>.part
    r")(?:\.[0-9a-f]{8}\.part)?$"  # 前两种上面还可能再套一层整段下载的后缀
)


def _is_linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _stale_parts(base_dir: Path, older_than: float) -> list[Path]:
    cutoff = time.time() - older_than
    found: list[Path] = []
    for directory, subdirs, files in os.walk(base_dir):  # 读不出的目录 os.walk 自己跳过
        # 不走进链接目录: 指向的可能是外面的文件. Windows 的目录联接 islink 为假, os.walk 默认会走进去.
        subdirs[:] = [d for d in subdirs if not _is_linked(Path(directory, d))]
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


def _delete(paths: list[Path]) -> list[tuple[Path, int]]:
    done: list[tuple[Path, int]] = []
    for path in paths:
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:
            logger.warning("stale download temp not removed", path=str(path), error=str(exc))
            continue
        done.append((path, size))
    return done


def _sizes(paths: list[Path]) -> int:
    total = 0
    for path in paths:
        with suppress(OSError):
            total += path.stat().st_size
    return total


async def remove_stale_parts(store: ResourceStore, *, older_than: float = PART_STALE_AFTER_S) -> list[Path]:
    """删掉 ``resources`` 目录里自己留下的下载临时文件 (本程序命名、放了超过一天、资源表没登记); 返回删掉的.

    直接删除不可找回: 资源表读不出时一个不删; 一次要删的超过 ``MAX_FILES`` 个或 ``MAX_BYTES`` 字节时只记警告.
    """
    base = store.tree_root("resources")
    if base is None:
        return []
    found = await asyncio.to_thread(_stale_parts, base, older_than)
    if not found:
        return []
    try:
        registered = await store.registered_paths([p.relative_to(base).as_posix() for p in found])
    except (OSError, SQLAlchemyError) as exc:
        logger.warning("resource table unreadable, stale download temps kept", count=len(found), error=str(exc))
        return []
    doomed = [p for p in found if p.relative_to(base).as_posix() not in registered]
    total = await asyncio.to_thread(_sizes, doomed)
    if len(doomed) > MAX_FILES or total > MAX_BYTES:
        logger.warning(
            "unusually many stale download temps, none removed", count=len(doomed), bytes=total, directory=str(base)
        )
        return []
    removed = await asyncio.to_thread(_delete, doomed)
    if removed:
        logger.info(
            "stale download temp files removed",
            count=len(removed),
            bytes=sum(size for _, size in removed),
            files=[f"{path.relative_to(base).as_posix()} ({size})" for path, size in removed],
        )
    return [path for path, _ in removed]


async def scan_placeholders(store: ResourceStore, repo: Repository, config: ConfigManager) -> None:
    """占位图扫描 (与接口 ``/placeholders/scan`` 带标记时同一做法): 有把握的打标记, 拿不准的进待审清单."""
    scraping = config.hot.scraping
    policy = size_policy_from_config(scraping)
    auto = AutoReport()

    async def augment(rows: list[RowInfo], usages: dict[str, list[Usage]], found: ScanReport) -> None:
        await auto_adjudicate(store, repo, rows, usages, found, auto, policy=policy, apply=True)

    report = await scan_stored_resources(
        store, repo, policy=policy, mark=True, augment=augment if scraping.placeholder_auto else None
    )
    logger.info(
        "daily placeholder scan",
        scanned=report.scanned,
        placeholders=len(report.placeholders),
        suspects=len(report.suspects),
        auto_verdicts=len(auto.verdicts),
    )


class DailyImageUpkeep:
    def __init__(self, store: ResourceStore, repo: Repository, config: ConfigManager) -> None:
        self._store, self._repo, self._config = store, repo, config
        self._done_at: float | None = None

    async def __call__(self) -> None:
        """到点才做; 各步互不影响, 出错记日志, 明天再做."""
        now = time.monotonic()
        if self._done_at is not None and now - self._done_at < INTERVAL_S:
            return
        self._done_at = now
        for name, step in (
            ("stale download temps", lambda: remove_stale_parts(self._store)),
            ("placeholder scan", lambda: scan_placeholders(self._store, self._repo, self._config)),
            # (fork) 放在扫描之后: 这次刚打上标记的图当天就改下后面的候选
            (
                "broken image fallback",
                lambda: queue_image_fallbacks(
                    self._repo,
                    self._store,
                    set(self._config.hot.scraping.download_resources),
                    retry_days=self._config.hot.scraping.image_fallback_retry_days,
                ),
            ),
        ):
            try:
                await step()
            except Exception:
                logger.warning("daily image upkeep step failed", step=name, exc_info=True)


def daily_image_upkeep(store: ResourceStore, repo: Repository, config: ConfigManager) -> DailyImageUpkeep:
    return DailyImageUpkeep(store, repo, config)
