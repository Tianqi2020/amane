"""各站生日占位写法: 取缓存的统计结果 (过期或没有就按全库快照重算一次), 合并设置里手工补充的, 给演员刮削 / 重算用.

算法与规则见 ``aggregate/birthday_precision``. 统计只读库里已有的站点快照 (``actors.raw``), 不联网; 重算很快 (一遍 JSON), 放线程里跑.
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..aggregate.birthday_precision import (
    PlaceholderConfig,
    PlaceholderEntry,
    PlaceholderTable,
    detect_placeholders,
    table_from_entries,
)

if TYPE_CHECKING:
    from ..config.manager import ActorScrapingConfig
    from ..db.repository import Repository

_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def detection_config(cfg: ActorScrapingConfig) -> PlaceholderConfig:
    return PlaceholderConfig(
        md_factor=cfg.birthday_placeholder_md_factor,
        day_factor=cfg.birthday_placeholder_day_factor,
        min_sample=cfg.birthday_placeholder_min_sample,
        min_count=cfg.birthday_placeholder_min_count,
    )


async def recompute_placeholders(repo: Repository, cfg: ActorScrapingConfig) -> list[PlaceholderEntry]:
    """按全库快照重新统计并落库; 返回统计出的占位写法 (不含手工补充的)."""
    samples = await repo.collect_site_birthdays()
    entries = await asyncio.to_thread(detect_placeholders, samples, detection_config(cfg))
    await repo.replace_birthday_placeholders(entries)
    return entries


async def load_placeholder_table(
    repo: Repository, cfg: ActorScrapingConfig, *, force: bool = False, now: datetime | None = None
) -> PlaceholderTable:
    """查表用的占位写法 (自动统计 + 手工补充). 关闭自动识别时只用手工补充的; 缓存超过 ``birthday_placeholder_refresh_days`` 天重算."""
    manual = cfg.birthday_placeholder_manual
    if not cfg.birthday_placeholder_detect:
        return table_from_entries((), manual)
    async with _lock():
        entries, stamp = await repo.list_birthday_placeholders()
        current = now or datetime.now(UTC)
        if force or stamp is None or current - stamp > timedelta(days=cfg.birthday_placeholder_refresh_days):
            entries = await recompute_placeholders(repo, cfg)
    return table_from_entries([e for e in entries if e.kind != "none"], manual)
