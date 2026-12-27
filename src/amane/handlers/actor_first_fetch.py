"""从没取到过的站请求失败后也要重试 (fork; 由 ``actor_retry.py`` 排任务).

``merge_raw_keep_stale`` 只能在已有快照上标 ``_stale``; 演员第一次请求某站就失败时没有快照可标, 失败只留在来源库的尝试记录里, 重试调度看不见.
这里把这样的 (演员, 站) 记进 ``actor_site_retries`` (0 次), 确定查无此人时再销掉. 「没有快照」本身不说明问题: 查无此人同样不留快照, 必须看尝试的结果.

因来源暂停没发出请求的站同样记 0 次 (不算失败、不用次数), 暂停结束后由重试调度排上: 完整刮削没有后继任务, 不记就再也不会请求.

旧版本把没发出请求的一次也记成了失败: ``requeue_unsent_failures`` 在启动时把这样的行删掉, 按新站补抓重新成批排一次.

重试次数在排任务时就加 1, 而出口全在冷却、本机代理没开着时一个请求也没发出: 这样的一次退回 (``refund_unsent``), 否则站点不通的几小时里密排的 3 次就用完, 之后只剩每周一次.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..net.anon_wall import SKIP_DETAILS_ALL
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason
from ..net.exit_errors import proxy_was_down
from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord
from ..sources.actor_answers import miss_ttl
from .actor_site_backfill import SITE_BACKFILL_PRIORITY, without_known_misses
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository
    from ..sources.store import SourcesStore

NOT_REQUEST_PROBLEMS: frozenset[str] = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""页面本身没有这个人 / 没有可用资料: 重试没有意义."""
UNSENT_DETAILS: frozenset[str] = SKIP_DETAILS_ALL | {
    "cooldown",
    "exits_cooling",
    "exits_down",
    "queue_timeout",
    BROWSER_PAUSED_DETAIL,
}
"""``SiteOutcomeRecord.detail``: 出口全在冷却 / 不可达、排队超时或被闸门拦下, 没有真正发出请求."""

UNSENT_REQUEUE_MARK = "requeue:unsent_first_fetch"
"""``actor_site_backfills`` 里记「旧版本按失败记下的没发请求的站已重新排过」的标记 (不是站名)."""

logger = structlog.get_logger()


def _unsent(outcome: str, detail: str | None) -> bool:
    """这一站的结果是失败, 但请求没有真正发出."""
    return outcome == SiteOutcomeKind.FAILED and (detail in UNSENT_DETAILS or proxy_was_down(detail))


async def _last_unsent_pairs(repo: Repository) -> set[tuple[int, str]]:
    """任务记录里最近一次结果是没发请求的 (演员, 站)."""
    return {pair for pair, last in (await repo.latest_actor_site_outcomes()).items() if _unsent(*last)}


async def note_first_fetches(
    repo: Repository,
    actor_id: int,
    raw: Mapping[str, object] | None,
    outcomes: Sequence[SiteOutcomeRecord],
) -> None:
    """按这次刮削的各站结果更新「没有快照的站」: 请求失败或因来源暂停没请求的记一笔, 确定查无此人的销掉."""
    failed: set[tuple[int, str]] = set()
    missed: set[tuple[int, str]] = set()
    for row in outcomes:
        site = row.site.split(":", 1)[0]
        if row.outcome is not SiteOutcomeKind.FAILED or site in (raw or {}):
            continue
        (missed if row.reason in NOT_REQUEST_PROBLEMS else failed).add((actor_id, site))
    if failed:
        now = datetime.now(UTC)
        await repo.note_actor_sites_never_fetched(dict.fromkeys(failed, now))
    if missed:
        noted = await repo.actor_site_retry_state()
        await repo.clear_actor_site_retries(sorted(missed & noted.keys()))


async def refund_unsent(
    repo: Repository, actor_id: int, only_sites: Iterable[object], outcomes: Sequence[SiteOutcomeRecord]
) -> None:
    """失败重试任务 (点名 ``only_sites``) 里没发出请求的站: 退回排任务时加的那一次; 上次排的时刻不动, 退避照旧."""
    named = {str(site) for site in only_sites}
    unsent = {
        (actor_id, site)
        for row in outcomes
        if (site := row.site.split(":", 1)[0]) in named and _unsent(row.outcome, row.detail)
    }
    if unsent:
        await repo.refund_actor_site_retries(sorted(unsent))


async def note_past_first_fetch_failures(
    repo: Repository, store: SourcesStore | None, enabled_sites: Iterable[object]
) -> int:
    """启动时补记存量: 来源库里最近一次尝试是请求失败、至今没有快照的 (演员, 站); 返回新记了几对, 已有的行不动.

    来源库的尝试记录分不出请求发没发出, 任务记录里最近一次结果是没发请求的不记."""
    if store is None:
        return 0
    enabled = {str(site) for site in enabled_sites}
    failed = {
        pair: at
        for pair, (outcome, at) in (await store.last_actor_attempts()).items()
        if outcome != "miss" and pair[1] in enabled
    }
    noted = await repo.actor_site_retry_state()
    pending = set(await repo.never_fetched_pairs(failed)) - noted.keys()
    if pending:
        pending -= await _last_unsent_pairs(repo)
    await repo.note_actor_sites_never_fetched({pair: failed[pair] for pair in pending})
    return len(pending)


async def requeue_unsent_failures(repo: Repository, hot: HotSettings) -> int:
    """启动时把「最近一次结果是没发请求、却记进了 ``actor_site_retries``、至今没有该站快照」的行删掉, 按新站补抓
    (``SITE_BACKFILL_PRIORITY``, ``only_sites``) 成批重排; 返回重排了几对 (出错只记日志, 不挡启动).

    删行而不是退回次数: 留着行会同时被 ``actor_retry`` 按每轮几位地排; 重排的任务请求失败时照「第一次请求失败」重新记 0 次.
    只做成一次. 自动刮削关着时不做、也不记标记; 没启用的站不动. 期限内答过「没有」的同按站补抓一样不排 (行照删)."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape:
        return 0
    try:
        with failures.startup("unsent_requeue", "启动时没发出请求的演员站点没能重新排"):
            if UNSENT_REQUEUE_MARK in await repo.list_backfilled_sites():
                return 0
            enabled = {str(site) for site in cfg.profile_sites}
            noted = await repo.actor_site_retry_state()
            unsent = {pair for pair in await _last_unsent_pairs(repo) if pair in noted and pair[1] in enabled}
            asked = await requeue_pairs(
                repo, hot, pairs=await repo.never_fetched_pairs(unsent), mark=UNSENT_REQUEUE_MARK
            )
    except Exception:
        logger.warning("unsent actor site requeue failed", exc_info=True)
        return 0
    if asked:
        logger.info("unsent actor sites requeued", sites=dict(asked))
    return asked.total()


async def requeue_pairs(repo: Repository, hot: HotSettings, *, pairs: set[tuple[int, str]], mark: str) -> Counter[str]:
    """删掉 ``pairs`` 的失败记录并按新站补抓 (``only_sites``) 排一次, 记下 ``mark`` (记过的什么都不做); 返回站 → 排了几位.
    期限内答过「没有」的不排 (行照删)."""
    wanted: dict[int, list[str]] = {}
    asked: Counter[str] = Counter()
    ttl = miss_ttl(hot.actor_scraping.cache_max_age_days)
    for site in sorted({site for _, site in pairs}):
        for actor_id in await without_known_misses(repo, site, sorted(i for i, s in pairs if s == site), ttl):
            wanted.setdefault(actor_id, []).append(site)
            asked[site] += 1
    done = await repo.requeue_actor_site_retries(
        sorted(pairs),
        {i: ActorScrapePayload(actor_id=i, only_sites=found, no_organize=True) for i, found in wanted.items()},
        SITE_BACKFILL_PRIORITY,
        mark=mark,
        now=datetime.now(UTC),
    )
    return asked if done else Counter()
