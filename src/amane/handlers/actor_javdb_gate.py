"""(fork) javdb 按需: 演员刮削默认不请求 javdb (最慢、按账号限速, 几乎不给档案字段), 只在需要时才问.

``actor_scraping.javdb_mode``: ``always`` 每次都请求 (旧行为); ``on_demand`` (默认) 只在下面几种情况请求:

- 其它站一个都没命中;
- gfriends / minnano / avbase 都没给头像 (javdb 的头像是兜底);
- 用户在单个演员页手动重刮这个演员 (``ActorScrapePayload.ask_javdb``: 演员页的提交与 ``POST /actors/{id}/scrape`` 设, ``/tasks/batch/submit`` 默认不设), 或这是补抓任务 (``no_defer``).

批量触发 (影片刮削后自动排的、全库重刮) 不带 ``ask_javdb``, 默认不问. javdb 已有的旧快照照常参与合并 (不请求, 当缓存用).
批量排的补抓任务 (``actor-deferred:<id>``) 只给满足上面前两条的演员留着; ``cancel_unneeded_followups`` 在启动时把队列里不满足的撤掉.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..crawlers.actor import ActorMetadata
from ..enums import SiteName

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

AVATAR_SITES = frozenset({SiteName.GFRIENDS, SiteName.MINNANO, SiteName.AVBASE})
"""头像来源里 javdb 的前三名: 它们任一给了头像就不为头像问 javdb."""

REASON_NO_HIT = "no_other_site_hit"
REASON_NO_AVATAR = "no_avatar"
REASON_ASKED = "asked"


def holds_javdb(mode: str, *, ask: bool, no_defer: bool, sites: Sequence[SiteName]) -> bool:
    """这次是否先把 javdb 留着不请求 (按需模式、不是用户点名、不是补抓, 且 javdb 在站点里)."""
    return mode == "on_demand" and not ask and not no_defer and SiteName.JAVDB in sites


def javdb_reason(results: Mapping[SiteName, ActorMetadata | None], *, ask: bool, no_defer: bool) -> str | None:
    """其它站的结果出来后, 要不要问 javdb; 返回原因, 不用问返回 ``None``."""
    if ask or no_defer:
        return REASON_ASKED
    hits = {site: meta for site, meta in results.items() if meta is not None and site is not SiteName.JAVDB}
    if not hits:
        return REASON_NO_HIT
    if not any(meta.image_urls for site, meta in hits.items() if site in AVATAR_SITES):
        return REASON_NO_AVATAR
    return None


def reason_from_raw(raw: Mapping[str, object] | None) -> str | None:
    """用演员库里已存的快照 (``Actor.raw``) 判同样的事, 给队列里存量补抓任务用."""
    hits: dict[str, bool] = {}
    for site, snap in (raw or {}).items():
        if site == SiteName.JAVDB.value or not isinstance(snap, dict) or snap.get("_stale"):
            continue
        hits[site] = bool(snap.get("image_urls"))
    if not hits:
        return REASON_NO_HIT
    if not any(has for site, has in hits.items() if site in {str(s) for s in AVATAR_SITES}):
        return REASON_NO_AVATAR
    return None


@dataclass(frozen=True, slots=True)
class FollowupCleanup:
    kept: int
    cancelled: int


async def cancel_unneeded_followups(repo: Repository, config: HotSettings) -> FollowupCleanup:
    """按需模式下, 撤掉队列里不满足「其它站没命中 / 缺头像」的 javdb 补抓任务 (``no_defer`` 的排队演员刮削); 其余模式不动."""
    if config.actor_scraping.javdb_mode != "on_demand":
        return FollowupCleanup(0, 0)
    queued = await repo.list_queued_deferred_actor_scrapes()
    drop: list[int] = []
    for task_id, actor_id in queued:
        actor = await repo.get_actor(actor_id)
        if actor is None or javdb_reason(_raw_results(actor.raw), ask=False, no_defer=False) is None:
            drop.append(task_id)
    removed = await repo.delete_tasks(drop) if drop else 0
    return FollowupCleanup(kept=len(queued) - removed, cancelled=removed)


def _raw_results(raw: Mapping[str, object] | None) -> dict[SiteName, ActorMetadata | None]:
    out: dict[SiteName, ActorMetadata | None] = {}
    for site, snap in (raw or {}).items():
        if not isinstance(snap, dict) or snap.get("_stale") or site == SiteName.JAVDB.value:
            continue
        try:
            out[SiteName(site)] = ActorMetadata.model_validate(snap)
        except ValueError:
            continue
    return out
