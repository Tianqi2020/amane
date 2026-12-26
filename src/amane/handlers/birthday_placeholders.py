"""各站生日占位写法: 取缓存的统计结果 (过期或没有就按全库快照重算一次), 合并设置里手工补充的, 给演员刮削 / 重算用.

算法与规则见 ``aggregate/birthday_precision``. 统计只读库里已有的站点快照 (``actors.raw``), 不联网; 重算很快 (一遍 JSON), 放线程里跑.

重算出的占位写法与上一份不同 (新增或去掉了某站的某个写法) 时, 该站快照里生日命中这些写法的演员排一次离线重算:
它们的生日是按旧表取的, 不重跑就一直停在旧结果上. 第一次统计 (没有上一份) 不排. 整库的演员批次 (``actor_refresh.queue_actor_refresh``)
开始前先把统计标成过期, 让这一批按当前快照重新统计.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..aggregate.actor_identity import OFFICIAL_RANK_MAX, source_group, tier_rank
from ..aggregate.birthday_precision import (
    KIND_DAY,
    KIND_MONTH_DAY,
    PlaceholderConfig,
    PlaceholderEntry,
    PlaceholderTable,
    detect_placeholders,
    table_from_entries,
)
from ..aggregate.placeholder_crosscheck import CrossCheckConfig, cross_check_placeholders
from ..observability import current
from ..utils.dates import date_precision
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from ..config.manager import ActorScrapingConfig
    from ..db.repository import Repository

PLACEHOLDER_RULES_SINCE = datetime(2026, 12, 23, 13, 0, tzinfo=UTC)
"""(fork, 审计 P1) 占位统计规则的版本: 缓存的统计早于它就是按旧规则算的, 不管过没过期天数都重新统计一次 (规则改了要再改它).
当前规则: 自己判不出来的站沿用别的站判出的占位写法; 交叉检验只数独立来源, 候选远超均匀期望时要官方档来源一致才判真生日."""


PlaceholderKey = tuple[str, str, str]
"""(站, 种类, 写法)."""

RERUN_PRIORITY = -1
"""与演员刮削后继同级, 不抢影片任务."""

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


def cross_check_config(cfg: ActorScrapingConfig) -> CrossCheckConfig:
    return CrossCheckConfig(
        min_pairs=cfg.birthday_placeholder_cross_min_pairs,
        min_conflict_ratio=cfg.birthday_placeholder_cross_min_conflict_ratio,
    )


def _is_official_site(cfg: ActorScrapingConfig) -> Callable[[str], bool]:
    """生日来源档次在官方档 (片商官方 / 本人 / 事务所 / DMM 女优档案) 的站."""
    tiers = cfg.birthday_source_tiers
    return lambda site: tier_rank(tiers, site) <= OFFICIAL_RANK_MAX


def placeholder_keys(entries: Iterable[PlaceholderEntry]) -> set[PlaceholderKey]:
    return {(e.site, e.kind, e.value) for e in entries if e.kind in (KIND_MONTH_DAY, KIND_DAY)}


def actors_hit(per_actor: Mapping[int, Mapping[str, str]], keys: set[PlaceholderKey]) -> list[int]:
    """哪些演员有站点快照的完整生日落在 ``keys`` 的写法上 (月-日或日号). (fork) 月-日占位在任一站写着都不算佐证, 不限站."""
    month_days = {value for _, kind, value in keys if kind == KIND_MONTH_DAY}
    hit: list[int] = []
    for actor_id, by_site in per_actor.items():
        for site, value in by_site.items():
            if date_precision(value) != "day":
                continue
            if value[5:10] in month_days or (site, KIND_DAY, value[8:10]) in keys:
                hit.append(actor_id)
                break
    return sorted(hit)


async def recompute_placeholders(repo: Repository, cfg: ActorScrapingConfig) -> list[PlaceholderEntry]:
    """按全库快照重新统计并落库; 返回统计出的占位写法 (不含手工补充的). 与上一份不同时给受影响的演员排离线重算."""
    previous, stamp = await repo.list_birthday_placeholders()
    samples = await repo.collect_site_birthdays()
    entries = await asyncio.to_thread(detect_placeholders, samples, detection_config(cfg))
    per_actor: Mapping[int, Mapping[str, str]] | None = None
    if cfg.birthday_placeholder_cross_check and entries:
        # 交叉检验: 候选占位日期在别的独立来源上多半年份一致、月日也一致的是真生日, 去掉 (``aggregate/placeholder_crosscheck``)
        per_actor = await repo.collect_actor_site_birthdays()
        entries, stats = await asyncio.to_thread(
            cross_check_placeholders,
            entries,
            per_actor,
            cross_check_config(cfg),
            group_of=source_group,
            is_official=_is_official_site(cfg),
        )
        for stat in stats:
            if stat.verdict == "genuine":
                current().info(
                    "birthday placeholder candidate dropped by cross check",
                    site=stat.entry.site,
                    value=stat.entry.value,
                    agree=stat.agree,
                    conflict=stat.conflict,
                )
    changed = placeholder_keys(previous) ^ placeholder_keys(entries)
    ids: list[int] = []
    if stamp is not None and changed:
        if per_actor is None:
            per_actor = await repo.collect_actor_site_birthdays()
        ids = actors_hit(per_actor, changed)
    await repo.replace_birthday_placeholders(
        entries,
        rescrape=[ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True) for actor_id in ids],
        priority=RERUN_PRIORITY,
    )
    if stamp is not None and changed:
        current().info(
            "birthday placeholders changed, actors requeued",
            changed=sorted(":".join(key) for key in changed),
            actors=len(ids),
        )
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
        if (
            force
            or stamp is None
            or stamp < PLACEHOLDER_RULES_SINCE  # (fork, 审计 P1) 统计规则变了: 旧缓存按旧规则算的, 不等过期
            or current - stamp > timedelta(days=cfg.birthday_placeholder_refresh_days)
        ):
            entries = await recompute_placeholders(repo, cfg)
    return table_from_entries([e for e in entries if e.kind != "none"], manual)
