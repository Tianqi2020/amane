"""从没取到过的站请求失败后也要重试 (fork; 由 ``actor_retry.py`` 排任务).

``merge_raw_keep_stale`` 只能在已有快照上标 ``_stale``; 演员第一次请求某站就失败时没有快照可标, 失败只留在来源库的尝试记录里, 重试调度看不见.
这里把这样的 (演员, 站) 记进 ``actor_site_retries`` (0 次), 确定查无此人时再销掉. 「没有快照」本身不说明问题: 查无此人同样不留快照, 必须看尝试的结果.

重试次数在排任务时就加 1, 而出口全在冷却、本机代理没开着时一个请求也没发出: 这样的一次退回 (``refund_unsent``), 否则站点不通的几天里 3 次就用完, 以后不再重试.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..net.anon_wall import SKIP_DETAILS_ALL
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason
from ..net.exit_errors import proxy_was_down
from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord

if TYPE_CHECKING:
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


async def note_first_fetches(
    repo: Repository, actor_id: int, raw: Mapping[str, object] | None, outcomes: Sequence[SiteOutcomeRecord]
) -> None:
    """按这次刮削的各站结果更新「没有快照的站」: 请求失败的记一笔, 确定查无此人的销掉."""
    failed: set[tuple[int, str]] = set()
    missed: set[tuple[int, str]] = set()
    for row in outcomes:
        site = row.site.split(":", 1)[0]
        if row.outcome is not SiteOutcomeKind.FAILED or site in (raw or {}) or row.detail == BROWSER_PAUSED_DETAIL:
            continue  # 来源暂停 = 没发请求, 不记失败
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
        if (site := row.site.split(":", 1)[0]) in named
        and row.outcome is SiteOutcomeKind.FAILED
        and (row.detail in UNSENT_DETAILS or proxy_was_down(row.detail))
    }
    if unsent:
        await repo.refund_actor_site_retries(sorted(unsent))


async def note_past_first_fetch_failures(
    repo: Repository, store: SourcesStore | None, enabled_sites: Iterable[object]
) -> int:
    """启动时补记存量: 来源库里最近一次尝试是请求失败、至今没有快照的 (演员, 站); 返回新记了几对, 已有的行不动."""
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
    await repo.note_actor_sites_never_fetched({pair: failed[pair] for pair in pending})
    return len(pending)
