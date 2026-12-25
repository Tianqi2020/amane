"""(fork) 图片资源的每日维护: 清掉下载中断留下的临时文件, 按占位图规则扫一遍库里已存的图.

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

from .image_upkeep import _held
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


async def scan_placeholders(store: ResourceStore, repo: Repository, config: ConfigManager) -> None:
    """占位图扫描 (与接口 ``/placeholders/scan`` 带标记时同一做法): 有把握的打标记, 拿不准的进待审清单."""
    scraping = config.hot.scraping
    policy = size_policy_from_config(scraping)
    auto = AutoReport()

    async def augment(rows: list[RowInfo], usages: dict[str, list[Usage]], found: ScanReport) -> None:
        await auto_adjudicate(store, repo, rows, usages, found, auto, policy=policy, apply=True)

    _, held = await _held(repo)  # 暂停名单读不出时抛错, 这次不扫
    report = await scan_stored_resources(
        store, repo, policy=policy, mark=True, augment=augment if scraping.placeholder_auto else None, skip=held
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
        """到点才做; 两步互不影响, 出错记日志, 明天再做."""
        now = time.monotonic()
        if self._done_at is not None and now - self._done_at < INTERVAL_S:
            return
        self._done_at = now
        for name, step in (
            ("stale download temps", remove_stale_parts(self._store)),
            ("placeholder scan", scan_placeholders(self._store, self._repo, self._config)),
        ):
            try:
                await step
            except Exception:
                logger.warning("daily image upkeep step failed", step=name, exc_info=True)


def daily_image_upkeep(store: ResourceStore, repo: Repository, config: ConfigManager) -> DailyImageUpkeep:
    return DailyImageUpkeep(store, repo, config)
