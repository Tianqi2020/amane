"""(fork) 演员刮削里按账号限速的站 (javdb) 排队过久就先放一边, 稍后补抓 (台账 Q218).

演员刮削几乎全在排队等 javdb 的限速许可 (每位约 2 次请求, 排队约 80 秒/次), 其它站合计不到 20 秒. 这里:

- ``fetch_with_queue_cap``: 在一个站的取回外面设排队上限. 取回里的排队时间由 ``QueueClock`` 记 (限速许可 / 并发名额, 见
  ``net/http.py``); 累计排队满 ``cap`` 秒就取消这次取回并抛 ``SourceError(detail=QUEUE_CAP_DETAIL)``, 由 ``actor_scrape._fetch_site``
  当作没发请求 (第一层不记尝试) 的失败. 搜索已经命中、下一步就是详情页的请求除外 (Q230): 爬虫用 ``QueueClock.allow``
  放宽上限 (javdb 为两个请求间隔), 同一个任务里取完, 否则搜索那次请求白发、要靠补抓才拿到结果. 排队期间让出工作位与此无关 (任何任务的请求全在排队都会让位, 见 ``concurrency/net_activity``).
- ``deferred_followups``: 被放一边的站 (旧快照照常退回, 补抓仍要排), 各排一个补抓任务 (``ActorScrapePayload.no_defer``): 完整的演员刮削, 其它站
  命中库里的快照不再请求, 只有这个站真的请求, 且不设排队上限. 优先级比新任务低, 不挤占新演员.

为什么不是「其它站给全了就不问 javdb」: 开发库实测 javdb 的别名里约 27% 的演员有别的站没有的 (中文别名), 与其它站给没给全无关,
按「已给全」跳过会让这部分永远补不上; 所以只推迟, 不跳过.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ..crawlers.queue_clock import QueueClock, bind_queue_clock
from ..db.models import TaskType
from ..enums import SiteName
from ..net.errors import FailureReason, SourceError
from .models import ActorScrapePayload
from .protocol import FollowupTask

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping

QUEUE_CAP_DETAIL = "queue_timeout"
"""``SourceError.detail``: 排队等限速超过上限而放弃, 没发出请求 (与 ``site_session.SKIP_DETAILS`` 同类: 不记第一层尝试)."""

DEFERRABLE_SITES = frozenset({SiteName.JAVDB})
"""按账号限速、排队以分钟计的站; 其它站的限速只有秒级, 不设上限."""

FOLLOWUP_PRIORITY = -2
"""补抓任务的优先级 (低于推送的 -1): 排在新演员刮削后面."""

ID_LOOKUP_SITES = frozenset({SiteName.DMM.value, SiteName.WIKIDATA.value})
"""只按编号查人的站."""

_POLL_SECONDS = 0.5


async def fetch_with_queue_cap[T](
    fetch: Callable[[], Awaitable[T]],
    clock: QueueClock,
    cap: float | None,
    *,
    poll: float = _POLL_SECONDS,
) -> T:
    """在 ``clock`` 绑定的上下文里跑 ``fetch``; 累计排队满 ``cap`` 秒 (``None`` = 不限; ``clock.allowed`` 更大时按它) 就取消并抛
    ``QUEUE_CAP_DETAIL``."""
    with bind_queue_clock(clock):
        task = asyncio.ensure_future(fetch())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll)
            if done:
                return task.result()
            if cap is not None and clock.waited() >= max(cap, clock.allowed):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise SourceError(FailureReason.RATE_LIMITED, detail=QUEUE_CAP_DETAIL)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def cap_for(site: str, *, enabled: bool, seconds: int, retry: bool) -> float | None:
    """这个站这次的排队上限; 不设上限返回 ``None`` (总开关关、补抓任务、不是按账号限速的站)."""
    if not enabled or retry or site not in DEFERRABLE_SITES:
        return None
    return float(seconds)


def alias_followups(
    actor_id: int,
    missed: Collection[str],
    learned: Collection[str],
    rejected: Mapping[str, str] | None = None,
    earlier: Mapping[str, list[str]] | None = None,
) -> list[FollowupTask]:
    """(fork, Q315) 这次学到了新的查找名 (``learned``): 答「没有」的按名字查人的站 (``missed``) 带着新名字再问一次.

    只在名字真的多了时排; 补问里没有再学到新名字就到此为止. 按编号查人的站与新名字无关, 不排.

    ``rejected`` (站 → 这次取到、身份核对判成另一个人的页面网址): 同一个站换别的名字再查, 跳过这些页面 (连同 ``earlier``
    记过的). 每补一次至少多排除一个页面, 页面有限, 不会一直排下去."""
    rejected = {site: url for site, url in (rejected or {}).items() if site not in ID_LOOKUP_SITES}
    asked = set(missed) - ID_LOOKUP_SITES if learned else set()
    sites = sorted(asked | set(rejected))
    if not sites:
        return []
    pages = {site: list(urls) for site, urls in (earlier or {}).items()}
    for site, url in rejected.items():
        pages.setdefault(site, []).append(url)
    return [
        FollowupTask(
            key=f"actor-alias:{actor_id}",
            task_type=TaskType.ACTOR_SCRAPE,
            payload=ActorScrapePayload(
                actor_id=actor_id,
                no_organize=True,
                only_sites=sites,
                refresh_sites=sorted(rejected),  # 库里存着的是被拒的那页: 要真的重新请求
                rejected_pages=pages,
            ).model_dump(mode="json"),
            priority=FOLLOWUP_PRIORITY,
        )
    ]


def deferred_followups(
    actor_id: int, sites: Collection[str], found_urls: Mapping[str, str] | None = None
) -> list[FollowupTask]:
    """被放一边的站各排一个补抓 (同一演员只留一条, 站再多也只是一次完整演员刮削).

    ``found_urls``: 站名 → 放弃前已搜到的详情页网址 (Q230); 补抓直接取该页, 只发详情页请求."""
    if not sites:
        return []
    return [
        FollowupTask(
            key=f"actor-deferred:{actor_id}",
            task_type=TaskType.ACTOR_SCRAPE,
            payload=ActorScrapePayload(
                actor_id=actor_id,
                no_defer=True,
                no_organize=True,
                known_urls={site: url for site, url in (found_urls or {}).items() if site in sites},
                only_sites=sorted(sites),  # Q232: 补抓只请求被推迟的站, 其它站用库里快照
            ).model_dump(mode="json"),
            priority=FOLLOWUP_PRIORITY,
        )
    ]
