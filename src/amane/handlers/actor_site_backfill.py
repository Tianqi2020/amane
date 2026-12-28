"""新增 / 新启用的演员资料来源对存量演员补抓 (fork).

演员刮过一次就不再自动入队 (``actor_enqueue.actors_needing_scrape``: 已有站点快照的不排), 所以后来新增的资料站只对之后才建的演员跑过,
存量演员永远没有它的数据. 这里补这个洞, 复用 ``ACTOR_SCRAPE`` 的 ``only_sites`` (只请求点名的站, 其余站只读库里快照) 与各站已有的限速:

- ``queue_site_backfill``: 给库里 ``Actor.raw`` 还没有该站快照的演员 (默认只取有作品的; 自动补抓时 ``WORKLESS_SITES`` 里的站含没有作品的) 各排一条 ``only_sites=[站]`` 的演员刮削, 手动与自动共用;
- ``sync_new_profile_sites``: 对「已启用 (``actor_scraping.profile_sites``)、已配置好、又没记录过」的站自动触发一次并记录 (``actor_site_backfills``),
  之后不再自动重排. 本机制之前就有的老站 (``BASELINE_SITES``) 只记基线、不补 (存量早刮过); 以后新增的资料站什么都不用做, 第一次启用就会补一遍.

缺项还有站没问过的演员 (``queue_actor_gap_backfill``): 与影片补问同一条低优先通道、同一个开关与请求预算, 只点名没答复过的站
(取到过快照或明确查无都算答复过); 每位演员每站只排一次 (请求失败的由 ``actor_retry`` 重排). DMM 官方演员档案很少补得到, 别的站都问过了才问它, 排最后.

空闲补抓 (``queue_actor_idle_backfill``, 用户 12-27): 平时按需跳过的站 (``IDLE_SITES``: javdb 按需, avwiki_perfect 只填空按需) 在没有正常刮削时
补问缺它快照的演员; 受缺项补问开关 ``scraping.online_backfill`` 管 (关掉后排着的也不发请求), 预算用法与缺项补问相同 (``SiteAllowance``),
每位演员每站只排一次.

任务不带 ``no_organize`` 以外的后继 (补抓只为填资料, 不排整理); 优先级低于失败重试. 新站存量补抓 (``queue_site_backfill``) 更低 (``SITE_BACKFILL_PRIORITY``):
排在失败重试、成批离线重算等其它低优先任务之后.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

import structlog
from pydantic import ValidationError

from .. import failures
from ..aggregate.actor_identity import identity_key
from ..config.manager import LEGACY_SEEN_PROFILE_SITES
from ..crawlers.actor import filter_sites_for_gender
from ..db.actor_person import locked_fields_of
from ..db.models import TaskStatus
from ..db.task_group_context import as_system_origin
from ..enums import ActorGender, SiteName, TaskType
from ..sources import runtime as sources_runtime
from ..sources.actor_answers import DEFAULT_MISS_DAYS, asked_keys, load_actor_answers, miss_ttl, still_missing
from . import backfill_run
from .actor_fill_gate import LAZY_FILL_SITES
from .actor_known_person import known_person_of
from .models import ActorScrapePayload
from .online_check import PRIORITY, SiteAllowance, daily_shares

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping
    from datetime import timedelta

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..net.site_session import SessionStore
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

__all__ = [
    "AVBASE_CREDIT_MARK",
    "BACKFILL_PRIORITY",
    "BASELINE_SITES",
    "IDLE_SITES",
    "KEYED_SITES",
    "SITE_BACKFILL_PRIORITY",
    "align_site_backfill_priority",
    "avbase_credit_mark",
    "avbase_renamed_mark",
    "page_mark",
    "queue_actor_gap_backfill",
    "queue_actor_idle_backfill",
    "queue_avbase_credit_backfill",
    "queue_avbase_renamed_backfill",
    "queue_page_backfill",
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

SITE_BACKFILL_PRIORITY = BACKFILL_PRIORITY - 1
"""新站存量补抓 (``queue_site_backfill``) 的优先级: 一次几千条、可能很慢 (经过盾服务的站), 排在失败重试、成批离线重算等其它低优先任务之后."""

SITE_BACKFILL_ALIGN_MARK = "priority_align:site_backfill"
"""``actor_site_backfills`` 里记「旧版本排的新站补抓已降到 ``SITE_BACKFILL_PRIORITY``」的标记 (不是站名)."""


SITE_ID_ONLY: dict[str, str] = {"dmm": "dmm"}
"""只按已知编号查的站 -> 影片署名里记该编号的来源站 (``actor_site_ids``): 补抓只排记过编号的演员."""


WORKLESS_SITES: frozenset[str] = frozenset({SiteName.XSLIST})
"""自动存量补抓时没有作品的演员也排的站."""


class CrawlerSource(Protocol):
    async def get_actor_crawlers(self, names: Iterable[str]) -> Mapping[str, object]: ...


_ID_KEYS: dict[str, tuple[str, ...]] = {"wikidata": ("wikidata", "fanza"), "tmdb": ("tmdb",)}
"""(fork) 按编号查人的站 -> 演员档案里的编号键 (``dmm`` 见 ``SITE_ID_ONLY``: 能进名单的都有编号)."""


async def _has_site_id(repo: Repository, site: str, actor_id: int, provider_ids: Mapping[str, str]) -> bool:
    if site in SITE_ID_ONLY:
        return True
    keys = _ID_KEYS.get(site, ())
    if any(provider_ids.get(key) for key in keys):
        return True
    return "fanza" in keys and bool(await repo.get_actor_dmm_ids(actor_id))


async def without_known_misses(repo: Repository, site: str, ids: list[int], ttl: timedelta) -> list[int]:
    """(fork) 去掉这个站期限内答过「没有」的演员 (``sources/actor_answers.py``). 有没问过的名字或有站点编号的照排,
    由刮削时细判 (不该问的不发请求)."""
    answers = await load_actor_answers(sources_runtime.get_store(), ids)
    missed = [i for i in ids if site in answers.get(i, {})]
    if not missed:
        return ids
    names = await repo.get_actor_names(missed)
    aliases = await repo.get_actor_aliases_map(missed)
    actors = {a.id: a for a in await repo.get_actors(missed)}
    now = datetime.now(UTC)
    skip: set[int] = set()
    for actor_id in missed:
        known = [n for n in (names.get(actor_id), *aliases.get(actor_id, [])) if n]
        actor = actors.get(actor_id)
        born = known_person_of(actor, known, locked=locked_fields_of(actor)).birthday if actor else None
        keys = asked_keys(site, known, {}, None, born)
        if still_missing(answers[actor_id][site], keys, now=now, ttl=ttl, site=site) and not await _has_site_id(
            repo, site, actor_id, (actor.provider_ids or {}) if actor else {}
        ):
            skip.add(actor_id)
    return [i for i in ids if i not in skip]


async def queue_site_backfill(
    repo: Repository,
    sites: Iterable[str],
    *,
    group_id: int | None = None,
    only_with_works: bool = True,
    workless_sites: Collection[str] = (),
    miss_days: int = DEFAULT_MISS_DAYS,
) -> dict[str, int]:
    """给每个站排存量补抓: 库里还没有这个站快照的演员各一条 ``only_sites=[站]`` 的演员刮削; 返回站 → 排了几位演员.
    (fork) 这个站 ``miss_days`` 天内答过「没有」的不排; ``workless_sites`` 里的站不受 ``only_with_works`` 限制.

    同一演员已有排队 / 运行中的演员刮削时由入队层并入 (``db/repos/tasks.py``: 点名站的并进已有任务的 ``only_sites``), 不重复建."""
    queued: dict[str, int] = {}
    wanted: dict[int, list[str]] = {}
    for site in dict.fromkeys(sites):
        ids = await repo.list_actor_ids_missing_site(
            site,
            only_with_works=only_with_works and site not in workless_sites,
            only_with_site_id=SITE_ID_ONLY.get(site),
        )
        ids = await without_known_misses(repo, site, ids, miss_ttl(miss_days))  # (fork)
        for actor_id in ids:
            wanted.setdefault(actor_id, []).append(site)
        queued[site] = len(ids)
        logger.info("actor site backfill queued", site=site, actors=len(ids))
    if wanted:
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, only_sites=found, no_organize=True) for i, found in wanted.items()],
            priority=SITE_BACKFILL_PRIORITY,
            group_id=group_id,
        )
    return queued


def _is_plain_site_backfill(payload: dict[str, object]) -> bool:
    """载荷与 ``queue_site_backfill`` 排的一样: 只点名了站, 其余字段全是缺省值 (带任何让任务多做事的字段都不算)."""
    try:
        found = ActorScrapePayload.model_validate(payload)
    except ValidationError:
        return False
    plain = ActorScrapePayload(actor_id=found.actor_id, only_sites=found.only_sites, no_organize=True)
    return bool(found.only_sites) and found == plain


async def align_site_backfill_priority(repo: Repository) -> int:
    """启动时把旧版本按 ``BACKFILL_PRIORITY`` 排着的新站补抓降到 ``SITE_BACKFILL_PRIORITY`` (出错只记日志, 不挡启动); 返回改了几条.

    只做成一次: 之后离线重算并进补抓会把它提回 ``BACKFILL_PRIORITY`` 而载荷不变, 每次启动都降又会把重算拖到最后."""
    try:
        with failures.startup("site_backfill_priority", "启动时新站补抓的优先级没调整成"):
            changed = await repo.lower_site_backfill_priority(
                BACKFILL_PRIORITY,
                SITE_BACKFILL_PRIORITY,
                _is_plain_site_backfill,
                mark=SITE_BACKFILL_ALIGN_MARK,
                now=datetime.now(UTC),
            )
    except Exception:
        logger.warning("site backfill priority align failed", exc_info=True)
        return 0
    if changed:
        logger.info("queued site backfill priority lowered", changed=changed, value=SITE_BACKFILL_PRIORITY)
    return changed


AVBASE_CREDIT_MARK = "avbase_credited_names_actor"
"""``actor_site_backfills`` 里记「某位演员的 avbase 作品署名已补齐」的标记前缀 (不是站名, 只借这张表防重复; 每位演员一条, 见 ``avbase_credit_mark``). 要从作品署名多取一项时换一版名字, 存量再取一次."""


def avbase_credit_mark(actor_id: int) -> str:
    return f"{AVBASE_CREDIT_MARK}:{actor_id}"


async def queue_avbase_credit_backfill(repo: Repository, hot: HotSettings, *, group_id: int | None = None) -> int:
    """avbase 快照缺 ``current_name_basis`` 或 ``credited_names`` (旧代码抓的) 且展示名可能会改的存量演员 (avbase 有多个名義, 或展示名不是 avbase 主名) 各排一条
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


def idle_mark(actor_id: int, site: str) -> str:
    """「空闲时已为这位演员排过这个站」的标记."""
    return f"{IDLE_MARK}:{actor_id}:{site}"


def page_mark(site: str, actor_id: int) -> str:
    """「为了留存原页请求过这位演员在 ``site`` 的页」的标记, 与 ``avbase_credit_mark`` 同一张表."""
    return f"{site}_page:{actor_id}"


PAGE_SITES: tuple[str, ...] = (SiteName.MINNANO.value, SiteName.AVBASE.value)
"""规则要对着演员页原文判的站: minnano 看别名栏里连写的作品名与简介 (``actor_alias_clean.py``、``actor_minnano_overview.py``),
avbase 看作品表里的署名 (``actor_stored_credit.py``)."""
PAGE_BATCH = 60
"""原页补存每站每轮最多排几位 (调度器 10 分钟一轮, minnano 约 6 秒一次请求)."""


async def queue_page_backfill(
    repo: Repository, hot: HotSettings, site: str, *, tried: set[int], limit: int = PAGE_BATCH
) -> int:
    """有 ``site`` 快照、第一层却没存演员页原文 (早先的代码不留原文) 的演员各排一条只刮这个站的任务; 返回排了几位演员.
    avbase 只取展示名可能会改的: 只有一个名義的, 看不看作品表都是那个名字.

    由 ``actor_retry.py::ActorRetryScheduler`` 每轮排一批, 上一批没做完不排. 已有演员刮削在排队的跳过 (并进成批离线重算的任务会让那一批去等本站的限速).
    取到过的不再排; ``tried`` (调度器持有) 是本次运行里排过的, 没取到的重启后再试."""
    cfg, store = hot.actor_scraping, sources_runtime.get_store()
    if not cfg.auto_scrape or site not in {str(s) for s in cfg.profile_sites} or store is None:
        return 0
    stored = await store.subjects_with_stored_page(subject_kind="actor", site_key=site)
    if stored is None:
        return 0
    done = await repo.list_backfilled_sites()
    busy = await repo.active_actor_scrape_ids()
    if tried & busy:
        return 0
    known = (
        await repo.list_actor_ids_avbase_renamable()
        if site == SiteName.AVBASE
        else await repo.list_actor_ids_with_site(site)
    )
    ids = [
        i for i in known if str(i) not in stored and page_mark(site, i) not in done and i not in tried and i not in busy
    ][:limit]
    if ids:
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, only_sites=[site], refresh_sites=[site], no_organize=True) for i in ids],
            priority=BACKFILL_PRIORITY,
        )
        tried.update(ids)
        logger.info("actor page backfill queued", site=site, actors=len(ids))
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
    queued = await queue_site_backfill(repo, todo, workless_sites=WORKLESS_SITES)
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
    if not (cfg.auto_scrape and backfill_run.active(hot)):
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
            and idle_mark(actor_id, site) not in origins  # 空闲补抓排过的不重复问
            and attempts.get((actor_id, site), ("", None))[0] != "miss"
            and (site not in with_id or actor_id in with_id[site])
        ]
        rest = [site for site in unasked if site != LAST_RESORT_SITE]
        if unasked:
            todo.append((not rest, actor_id, rest or unasked))
    picked: list[tuple[int, list[str]]] = []
    for _last, actor_id, unasked in sorted(todo):
        if len(picked) >= room:
            break
        if sites := [site for site in unasked if allowance.take(site)]:
            picked.append((actor_id, sites))
    if not picked:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(
                    actor_id=i,
                    only_sites=found,
                    no_organize=True,
                    backfill=True,
                    daily_share=daily_shares(hot, found),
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


IDLE_MARK = "actor_idle"
"""``actor_site_backfills`` 里「空闲时已为这位演员排过这个站」的标记前缀."""
IDLE_SITES: tuple[SiteName, ...] = (SiteName.JAVDB, *sorted(LAZY_FILL_SITES))
"""平时按需跳过、因此很多演员从没问过的资料站 (``actor_javdb_gate`` / ``actor_fill_gate``). 其它资料站新启用时整批补抓过, 不在其中."""
NORMAL_PRIORITY = -1
"""优先级不低于它的刮削算正常任务 (手动提交、新片与它的演员后继); 有它们在排队或运行时不做空闲补抓."""


async def queue_actor_idle_backfill(
    repo: Repository,
    hot: HotSettings,
    *,
    store: SourcesStore | None = None,
    sessions: SessionStore | None = None,
    limit: int = GAP_BATCH,
) -> int:
    """空闲时给缺 ``IDLE_SITES`` 快照的演员各排一条只问这些站的最低优先级刮削; 返回排了几位.

    缺项补问开关 ``scraping.online_backfill`` 关着时不排.

    不排: 有快照的 (过期重抓另有规则)、最近一次答「没有」的、有失败重试记录的 (由 ``actor_retry`` 排)、空闲补抓或缺项补问排过的、
    已有演员刮削在排队或运行的. 优先级 ``SITE_BACKFILL_PRIORITY``: 之后来的正常任务在工作位和限速门前都排在它前面."""
    cfg = hot.actor_scraping
    sites = [site for site in IDLE_SITES if site in cfg.profile_sites]
    if not (cfg.auto_scrape and hot.scraping.online_backfill and sites):
        return 0
    active = [TaskStatus.QUEUED, TaskStatus.RUNNING]
    if await repo.count_tasks(active, [TaskType.SCRAPE, TaskType.ACTOR_SCRAPE], min_priority=NORMAL_PRIORITY):
        return 0
    tasks = await repo.find_tasks(statuses=active, task_types=[TaskType.ACTOR_SCRAPE])
    inflight: dict[str, int] = {}
    mine = 0
    for task in tasks:
        if task.priority == SITE_BACKFILL_PRIORITY:
            mine += 1
            for site in (task.payload or {}).get("only_sites", ()):
                inflight[str(site)] = inflight.get(str(site), 0) + 1
    room = max(limit - mine, 0)
    if not room:
        return 0
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    allowance = SiteAllowance(hot, sessions, inflight=inflight, blocked=faulty)
    sites = [site for site in sites if allowance.blocked(site) is None]
    if not sites:
        return 0
    busy = {(task.payload or {}).get("actor_id") for task in tasks}
    origins = await repo.site_backfill_origins()
    noted = await repo.actor_site_retry_state()
    wanted: dict[int, list[SiteName]] = {}
    for site in sites:
        for actor_id in await repo.list_actor_ids_missing_site(site, only_with_works=False):
            if (
                actor_id not in busy
                and (actor_id, site) not in noted
                and idle_mark(actor_id, site) not in origins
                and f"{GAP_MARK}:{actor_id}:{site}" not in origins
            ):
                wanted.setdefault(actor_id, []).append(site)
    answers = await load_actor_answers(store, list(wanted))
    picked: list[tuple[int, list[str]]] = []
    for actor_id, missing in sorted(wanted.items()):
        if len(picked) >= room:
            break
        answered = answers.get(actor_id, {})
        unasked = [site for site in missing if site not in answered or answered[site].outcome != "miss"]
        if not unasked or not any(allowance.blocked(site) is None for site in unasked):
            continue
        actor = await repo.get_actor(actor_id)
        if actor is None or actor.gender is ActorGender.VIRTUAL:
            continue
        allowed, gated = filter_sites_for_gender(unasked, actor.gender)
        if actor.gender is ActorGender.UNKNOWN:
            allowed += gated
        if found := [str(site) for site in allowed if allowance.take(site)]:
            picked.append((actor_id, found))
    if not picked:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(
                    actor_id=i,
                    only_sites=found,
                    no_organize=True,
                    backfill=True,
                    daily_share=daily_shares(hot, found),
                )
                for i, found in picked
            ],
            priority=SITE_BACKFILL_PRIORITY,
        )
    now = datetime.now(UTC)
    for actor_id, found in picked:
        for site in found:
            await repo.record_site_backfill(idle_mark(actor_id, site), origin="idle", actors=1, now=now)
    logger.info("actor idle backfill queued", actors=len(picked))
    return len(picked)
