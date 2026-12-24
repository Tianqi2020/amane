"""新增 / 新启用的演员资料来源对存量演员补抓 (fork).

演员刮过一次就不再自动入队 (``actor_enqueue.actors_needing_scrape``: 已有站点快照的不排), 所以后来新增的资料站只对之后才建的演员跑过,
存量演员永远没有它的数据. 这里补这个洞, 复用 ``ACTOR_SCRAPE`` 的 ``only_sites`` (只请求点名的站, 其余站只读库里快照) 与各站已有的限速:

- ``queue_site_backfill``: 给库里 ``Actor.raw`` 还没有该站快照的演员 (默认只取有作品的) 各排一条 ``only_sites=[站]`` 的演员刮削, 手动与自动共用;
- ``sync_new_profile_sites``: 对「已启用 (``actor_scraping.profile_sites``)、已配置好、又没记录过」的站自动触发一次并记录 (``actor_site_backfills``),
  之后不再自动重排. 本机制之前就有的老站 (``BASELINE_SITES``) 只记基线、不补 (存量早刮过); 以后新增的资料站什么都不用做, 第一次启用就会补一遍.

缺项还有站没问过的演员 (``queue_actor_gap_backfill``): 与影片补问同一条低优先通道、同一个开关与请求预算, 只点名没答复过的站
(取到过快照或明确查无都算答复过); 每位演员每站只排一次 (请求失败的由 ``actor_retry`` 重排). DMM 官方演员档案很少补得到, 别的站都问过了才问它, 排最后.

任务不带 ``no_organize`` 以外的后继 (补抓只为填资料, 不排整理); 优先级低于失败重试.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

import structlog

from ..aggregate.actor_identity import identity_key
from ..config.manager import LEGACY_SEEN_PROFILE_SITES
from ..db.models import TaskStatus
from ..db.task_group_context import as_system_origin
from ..enums import SiteName, TaskType
from .models import ActorScrapePayload
from .online_check import PRIORITY, SiteAllowance, split_backfill_sites

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..net.site_session import SessionStore
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

__all__ = [
    "AVBASE_CREDIT_MARK",
    "BACKFILL_PRIORITY",
    "BASELINE_SITES",
    "KEYED_SITES",
    "avbase_credit_mark",
    "avbase_renamed_mark",
    "queue_actor_gap_backfill",
    "queue_avbase_credit_backfill",
    "queue_avbase_renamed_backfill",
    "queue_site_backfill",
    "sync_new_profile_sites",
]

KEYED_SITES: frozenset[str] = frozenset({SiteName.THEPORNDB, SiteName.JAVSTASH, SiteName.STASHDB, SiteName.TMDB})
"""要填密钥才请求的站 (实现了 ``not_configured_reason``)."""

BASELINE_SITES: frozenset[str] = frozenset(LEGACY_SEEN_PROFILE_SITES) - KEYED_SITES
"""本机制之前就有的资料站: 存量演员早已对它们刮过, 只记基线、不补. 要密钥的站不算: 列在默认来源里不等于请求过, 填好密钥那天起才有数据."""

BACKFILL_PRIORITY = -3
"""存量补抓与成批离线重算的优先级, 低于失败重试 (``actor_retry.PRIORITY``): 一次有几千个, 不低于时重试要等它们全部做完.
重试等待限速时让出工作位, 两者同时进行."""


SITE_ID_ONLY: dict[str, str] = {"dmm": "dmm"}
"""只按已知编号查的站 -> 影片署名里记该编号的来源站 (``actor_site_ids``): 补抓只排记过编号的演员."""


class CrawlerSource(Protocol):
    async def get_actor_crawlers(self, names: Iterable[str]) -> Mapping[str, object]: ...


async def queue_site_backfill(
    repo: Repository, sites: Iterable[str], *, group_id: int | None = None, only_with_works: bool = True
) -> dict[str, int]:
    """给每个站排存量补抓: 库里还没有这个站快照的演员各一条 ``only_sites=[站]`` 的演员刮削; 返回站 → 排了几位演员.

    同一演员已有排队 / 运行中的演员刮削时由入队层并入 (``db/repos/tasks.py``: 点名站的并进已有任务的 ``only_sites``), 不重复建."""
    queued: dict[str, int] = {}
    wanted: dict[int, list[str]] = {}
    for site in dict.fromkeys(sites):
        ids = await repo.list_actor_ids_missing_site(
            site, only_with_works=only_with_works, only_with_site_id=SITE_ID_ONLY.get(site)
        )
        for actor_id in ids:
            wanted.setdefault(actor_id, []).append(site)
        queued[site] = len(ids)
        logger.info("actor site backfill queued", site=site, actors=len(ids))
    if wanted:
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, only_sites=found, no_organize=True) for i, found in wanted.items()],
            priority=BACKFILL_PRIORITY,
            group_id=group_id,
        )
    return queued


AVBASE_CREDIT_MARK = "avbase_credit_basis_actor"
"""``actor_site_backfills`` 里记「某位演员的 avbase 作品署名已补齐」的标记前缀 (不是站名, 只借这张表防重复; 每位演员一条, 见 ``avbase_credit_mark``)."""


def avbase_credit_mark(actor_id: int) -> str:
    return f"{AVBASE_CREDIT_MARK}:{actor_id}"


async def queue_avbase_credit_backfill(repo: Repository, hot: HotSettings, *, group_id: int | None = None) -> int:
    """avbase 快照缺 ``current_name_basis`` (旧代码没取作品署名) 且展示名可能会改的存量演员 (avbase 有多个名義, 或展示名不是 avbase 主名) 各排一条
    ``only_sites=["avbase"]`` + ``refresh_sites=["avbase"]`` 的刮削: 先联网请求 avbase (缓存有效也请求, 请求不到退回旧快照).

    只有刮削任务真取到 avbase 页后才按演员记 ``avbase_credit_mark`` (排队时不记): 请求失败的下次启动还会再排, 同一演员已排队的由入队层并入.
    补齐后展示名由 ``aggregate/latest_stage_name.decide_current_name`` 一个规则定, 不按旧快照批量改名 (旧快照的主名可能早已改过).
    站点没启用 / 自动刮削关着时不排. 返回排了几位演员."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape or "avbase" not in {str(s) for s in cfg.profile_sites}:
        return 0
    done = {site for site in await repo.list_backfilled_sites() if site.startswith(f"{AVBASE_CREDIT_MARK}:")}
    ids = [i for i in await repo.list_actor_ids_avbase_without_credit_basis() if avbase_credit_mark(i) not in done]
    if ids:
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(actor_id=i, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)
                for i in ids
            ],
            priority=BACKFILL_PRIORITY,
            group_id=group_id,
        )
    logger.info("avbase credit basis backfill queued", actors=len(ids))
    return len(ids)


def avbase_renamed_mark(actor_id: int, name: str) -> str:
    """「按这个展示名请求过 avbase」的标记, 与 ``avbase_credit_mark`` 同一张表; 再改名是另一条."""
    return f"avbase_page_of_name:{actor_id}:{name}"


async def queue_avbase_renamed_backfill(repo: Repository, hot: HotSettings, *, group_id: int | None = None) -> int:
    """演员改名之后, 库里的 avbase 快照还是按旧名取到的那一页 (页面上没有现在的展示名: 站点给两个名字各建了一页) 的, 各排一条只刮 avbase 的任务:
    avbase 先按展示名找页. 每个展示名只取一次: 站点没有这个名字的页时照旧退回旧名那一页, 不反复请求. 返回排了几位演员."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape or "avbase" not in {str(s) for s in cfg.profile_sites}:
        return 0
    done = await repo.list_backfilled_sites()
    ids = [
        actor_id
        for actor_id, name, listed in await repo.list_avbase_pages_under_other_names()
        if identity_key(name) not in {identity_key(n) for n in listed}
        and avbase_renamed_mark(actor_id, name) not in done
    ]
    if ids:
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(actor_id=i, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)
                for i in ids
            ],
            priority=BACKFILL_PRIORITY,
            group_id=group_id,
        )
    logger.info("avbase renamed backfill queued", actors=len(ids))
    return len(ids)


async def sync_new_profile_sites(
    repo: Repository, hot: HotSettings, crawlers: CrawlerSource | None = None
) -> dict[str, int]:
    """已启用、已配置好 (``not_configured_reason`` 为空)、又没记录过的资料站自动补抓一次并记录; 返回站 → 排了几位演员 (基线记录不在内).

    ``actor_scraping.auto_scrape`` 关着时什么都不做、也不记录 (之后打开再补). 缺必需设置的站 (stash-box 没填密钥等) 不记录: 配好之后的下一轮再补."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape:
        return {}
    now = datetime.now(UTC)
    origins = await repo.site_backfill_origins()
    # 旧版本把要密钥的站也记成了基线: 那条记录不作数, 照新站补一次 (补过后改记 ``backfill``)
    known = {site for site, origin in origins.items() if origin != "baseline" or site in BASELINE_SITES}
    enabled = [str(site) for site in cfg.profile_sites]
    for site in sorted(BASELINE_SITES - known):
        await repo.record_site_backfill(site, origin="baseline", actors=0, now=now)
        known.add(site)
    todo = [site for site in enabled if site not in known]
    if crawlers is not None and todo:
        ready: list[str] = []
        for site in todo:
            fetcher = (await crawlers.get_actor_crawlers([site])).get(site)
            check = getattr(fetcher, "not_configured_reason", None)
            if fetcher is None or (callable(check) and isinstance(check(), str)):
                logger.info("actor site backfill waits: site not configured", site=site)
                continue
            ready.append(site)
        todo = ready
    if not todo:
        return {}
    queued = await queue_site_backfill(repo, todo)
    for site, count in queued.items():
        await repo.record_site_backfill(site, origin="backfill", actors=count, now=now)
    return queued


GAP_MARK = "actor_gap"
"""``actor_site_backfills`` 里「这位演员缺项时已问过这个站」的标记前缀."""
GAP_BATCH = 20
"""在途的演员补问任务最多多少条."""
LAST_RESORT_SITE = "dmm"


async def queue_actor_gap_backfill(
    repo: Repository,
    hot: HotSettings,
    *,
    store: SourcesStore | None = None,
    sessions: SessionStore | None = None,
    limit: int = GAP_BATCH,
) -> int:
    """资料有缺项、还有站没问过的演员各排一条只问这些站的低优先级刮削; 返回排了几位."""
    cfg = hot.actor_scraping
    if not (cfg.auto_scrape and hot.scraping.online_backfill):
        return 0
    running = await repo.find_tasks(
        statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.ACTOR_SCRAPE]
    )
    if any(t.status is TaskStatus.QUEUED and t.priority > PRIORITY for t in running):
        return 0  # 有正常任务排队时让位
    mine = [t for t in running if t.priority == PRIORITY]
    room = max(limit - len(mine), 0)
    gaps = await repo.list_actor_gaps() if room else []
    if not gaps:
        return 0
    origins = await repo.site_backfill_origins()
    profile = [str(s) for s in cfg.profile_sites]
    images = [str(s) for s in cfg.image_sites]
    # 要密钥的站: 配好并整批补抓过才算可问
    off = {site for site in KEYED_SITES if origins.get(str(site)) != "backfill"}
    with_id = {
        site: set(await repo.list_actor_ids_missing_site(site, only_with_site_id=name))
        for site, name in SITE_ID_ONLY.items()
    }
    attempts = await store.last_actor_attempts() if store is not None else {}
    inflight: dict[str, int] = {}
    for task in mine:
        for site in (task.payload or {}).get("only_sites", ()):
            inflight[str(site)] = inflight.get(str(site), 0) + 1
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    allowance = SiteAllowance(hot, sessions, inflight=inflight, blocked=faulty)
    todo: list[tuple[bool, int, list[str]]] = []
    for actor_id, missing, have, _locked in gaps:
        sites = [*profile, *images] if "image_urls" in missing else profile
        unasked = [
            site
            for site in dict.fromkeys(sites)
            if site not in have
            and site not in off
            and f"{GAP_MARK}:{actor_id}:{site}" not in origins
            and attempts.get((actor_id, site), ("", None))[0] != "miss"
            and (site not in with_id or actor_id in with_id[site])
        ]
        rest = [site for site in unasked if site != LAST_RESORT_SITE]
        if unasked:
            todo.append((not rest, actor_id, rest or unasked))
    picked: list[tuple[int, list[str]]] = []
    held_back: dict[int, dict[str, str]] = {}
    for _last, actor_id, unasked in sorted(todo):
        if len(picked) >= room:
            break
        if sites := [site for site in unasked if allowance.take(site)]:
            picked.append((actor_id, sites))
            held_back[actor_id] = split_backfill_sites(hot, unasked)[1]
    if not picked:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(
                    actor_id=i, only_sites=found, no_organize=True, backfill=True, not_asked=held_back.get(i, {})
                )
                for i, found in picked
            ],
            priority=PRIORITY,
        )
    now = datetime.now(UTC)
    for actor_id, sites in picked:
        for site in sites:
            await repo.record_site_backfill(f"{GAP_MARK}:{actor_id}:{site}", origin="gap", actors=1, now=now)
    logger.info("actor gap backfill queued", actors=len(picked))
    return len(picked)
