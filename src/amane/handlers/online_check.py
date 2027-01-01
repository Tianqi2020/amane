"""缺项的影片: 记下哪些站答复过, 还有站没答复的自动低优先级补问 (fork 自有; 表见 ``db/online_check_models.py``).

离线重算按新规则算出的项可能变空, 之后新接入的站也从没问过库里的旧片, 而离线重算不联网, 按需站与兜底站的缺口没有别的机制会补. 只看快照会把
这些片当成「来源没有」. 查哪些项: 必需项, 加上开着自动补问或发起了补问时的可补项 (``OPTIONAL_ITEMS``). 每部缺项的片记一行, 能给这一项的站
都答复过才算核完, 没核完的缺项完整度判「没刮到」(还没问), 核完仍缺的是「来源没有」:

- 答复过: 库里有该站快照、来源库里记着快照或明确的「没有」(``sources.answered``, 与刮削的「查无」记忆同一份), 或这一行记过. 请求出错、限速、熔断不算.
- 记录 (``note_online_scrape``): 每次联网刮削写库后更新; 必需项与可补项都补齐就删掉这一行.
- 补问 (``queue_online_checks``, 挂在 ``handlers/rescue_backoff.py`` 的定时检查上): 同一部片几项都缺只排一次, 只点名没答复过、且爬虫 ``accepts`` 收这个番号的站 (``only_sites``; 不收的不算能给这一项的站),
  复用库里快照、不整理. 量的控制: 优先级 ``PRIORITY`` 低于所有正常任务; 队列里有正常刮削时这一轮不排; 在途不超过 ``BATCH`` 部; 有请求预算的站
  补问最多用掉一半 (``SiteAllowance``), 站点停用 / 熔断 / 判故障 / 近期被质询时不点名它, 也不计次数. 缺必需项的、命中率高的站 (别的站没给、它给了的比例,
  ``hit_rates``) 先问, 命中率低的排后但不跳过. 问过仍有站没答复的按 ``RETRY_AFTER`` 间隔再排, 排满 ``MAX_ATTEMPTS`` 次停下 (仍算没问到), 可手动重试.

弃置的片不补问; 库里没有文件的只记「还没问」, 不排任务.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import batched
from typing import TYPE_CHECKING, cast
from weakref import WeakKeyDictionary

import structlog

from .. import failures  # (fork)
from ..aggregate.models import AggregatedMetadata
from ..aggregate.on_demand_gate import FILLED_BY_EARLIER, TRIGGER_FIELDS
from ..aggregate.reconcile import base_site
from ..aggregate.stale import current_sources
from ..crawlers import actor_registry, number_routing, registry
from ..crawlers.models import FilmActor, SearchQuery
from ..crawlers.site_roles import RESCUE_SOURCE_IDS, builtin_descriptors
from ..db.completeness import CompletenessState, evaluate, snapshot_items
from ..db.models import TaskStatus
from ..db.online_check_models import OnlineCheck
from ..db.repos.rescue_failures import FAILED_STATUSES
from ..db.task_group_context import as_system_origin
from ..enums import CompletenessItem, MetadataField, SiteName, TaskType
from ..net.anon_wall import SKIP_DETAILS_ALL, anon_walls
from ..net.errors import FailureReason
from ..observability import SiteOutcomeKind
from ..parsing import ContentType
from ..sources import runtime as sources_runtime
from ..sources.answered import Answers, invalid_before, known_miss_keys, load_movie_answers
from . import backfill_run
from .models import CacheKind, ScrapePayload

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
    from typing import Any

    from ..aggregate.engine import RoutedCrawler
    from ..config.manager import HotSettings, SiteConfig
    from ..crawlers.http import HttpClient
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..net.site_session import SessionStore
    from ..observability import SiteOutcomeRecord
    from ..sources.store import SourcesStore

logger = structlog.get_logger(__name__)

RETRY_AFTER: tuple[timedelta, ...] = (timedelta(days=1), timedelta(days=3), timedelta(days=7))
"""第 n 次补问后仍有站没答复, 隔多久再排; 超过档数沿用最后一档."""
MAX_ATTEMPTS = 4
BATCH = 40
"""在途的补问任务最多多少部 (每小时检查一次)."""
PRIORITY = -4
"""低于所有正常任务 (含维护 -1、失败重试 -2、演员存量补抓 -3)."""
REQUESTS_PER_FILM = 2
"""估算请求预算时一部片算几次请求 (检索页 + 详情页)."""
SITE_REQUESTS_PER_FILM = {"javlibrary": 6}
"""一部片要发的请求比默认多的站 (JavLibrary: 搜索、详情加附页)."""
CHALLENGE_PAUSE = timedelta(hours=6)
_CHALLENGE_REASONS = frozenset(
    str(r)
    for r in (
        FailureReason.CLOUDFLARE_CHALLENGE,
        FailureReason.LOGIN_REQUIRED,
        FailureReason.AGE_VERIFICATION,
        FailureReason.RATE_LIMITED,
    )
)
"""某站最近一次请求撞上这些 (之后没再成功过), 这段时间不点名它: 要人过验证 / 登录, 或站方在限速."""
OPTIONAL_ITEMS: tuple[CompletenessItem, ...] = (
    CompletenessItem.PLOT,
    CompletenessItem.PUBLISHER,
    CompletenessItem.SERIES,
    CompletenessItem.DIRECTORS,
    CompletenessItem.ACTORS,
    CompletenessItem.RATING,
    CompletenessItem.EXTRAFANART,
    CompletenessItem.TRAILER,
)
"""不必需、但来源可能有的项: 自动补问开着或发起了补问时一并问."""

ITEM_FIELDS: dict[CompletenessItem, MetadataField] = {
    CompletenessItem.TITLE: MetadataField.TITLE,
    CompletenessItem.PLOT: MetadataField.PLOT,
    CompletenessItem.RELEASE: MetadataField.RELEASE,
    CompletenessItem.RUNTIME: MetadataField.RUNTIME,
    CompletenessItem.STUDIO: MetadataField.STUDIO,
    CompletenessItem.PUBLISHER: MetadataField.PUBLISHER,
    CompletenessItem.SERIES: MetadataField.SERIES,
    CompletenessItem.DIRECTORS: MetadataField.DIRECTORS,
    CompletenessItem.ACTORS: MetadataField.ACTORS,
    CompletenessItem.TAGS: MetadataField.TAGS,
    CompletenessItem.THUMB: MetadataField.THUMB_URLS,
    CompletenessItem.POSTER: MetadataField.POSTER_URLS,
    CompletenessItem.EXTRAFANART: MetadataField.EXTRAFANART,
    CompletenessItem.TRAILER: MetadataField.TRAILER_URLS,
    CompletenessItem.RATING: MetadataField.SCORE,
}
"""检查项对应的字段."""
_TRIGGERED: frozenset[MetadataField] = frozenset().union(*TRIGGER_FIELDS.values())
"""第三段会因为它空着就去问按需站的字段; 别的字段要点名才问."""
_NO_SUCH_FILM = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""站点记成失败, 但不是「没答复」: 站里没有这部片. 站没配好 (``crawler_unavailable``, 如没配过盾服务) 请求没发出去, 算没答复."""


_SCORE_SITES = frozenset({str(SiteName.JAVDB), str(SiteName.JAVLIBRARY)})
"""(fork) 解析得出评分、又声明了「只补这些字段」的站."""


@cache
def _field_limits() -> dict[str, frozenset[str]]:
    """来源声明的「只补这些字段」; 没声明的站什么都能给."""
    limits = {d.id: frozenset(d.rescue_fields) for d in builtin_descriptors() if d.rescue_fields}
    # (fork) 评分不是「补空字段」, 不写在声明里 (引擎单独并入评分表), 但缺评分时照样要问这些站.
    for site in _SCORE_SITES & limits.keys():
        limits[site] |= {str(MetadataField.SCORE)}
    return limits


def missing_required(meta: Metadata, required: Collection[CompletenessItem]) -> list[CompletenessItem]:
    """必需项里条目空着、又没锁定的. 图片只看有没有地址 (下载不到由图片自己的补抓处理)."""
    states = evaluate(meta)
    return [
        item
        for item, field in ITEM_FIELDS.items()
        if item in required and states[item] is not CompletenessState.PRESENT and field not in meta.locked_fields
    ]


def checked_items(hot: HotSettings) -> list[CompletenessItem]:
    """要查的项: 必需项在前, 开着补问时再加可补项."""
    extra = OPTIONAL_ITEMS if backfill_run.active(hot) else ()
    return [item for item in dict.fromkeys((*hot.completeness.required, *extra)) if item in ITEM_FIELDS]


def _covers_number(hot: HotSettings, site: str, number: str) -> bool:
    """片商专属站只收自家前缀 (同 ``Crawler.accepts``); 插件与通用站恒为真."""
    crawler = registry.get(SiteName(site)) if site in SiteName else None
    builtin = crawler.profile().number_prefixes if crawler is not None else None
    if builtin is None:
        return True
    config = hot.scraping.site_config.get(SiteName(site))
    if config is not None and not config.route_by_number:
        return True
    return number_routing.matches(number, builtin, config.extra_number_prefixes if config is not None else ())


def sites_for(
    hot: HotSettings, content_type: ContentType, items: Iterable[CompletenessItem], number: str | None = None
) -> set[str]:
    """这个类型的路由与兜底路由里, 能给出 ``items`` 中任一项的站. 兜底站只在第三段会因该项为空去问它时算 (``_TRIGGERED``)."""
    scraping = hot.scraping
    fields = {ITEM_FIELDS[item] for item in items}
    blocked = {f: {str(s) for s in sites} for f, sites in scraping.field_blacklist.items()}
    routed = [str(s) for s in scraping.content_routes.get(content_type, ())]
    rescue = [str(s) for s in scraping.rescue_routes.get(content_type, ())]
    out: set[str] = set()
    for site in (*routed, *rescue):
        if site == SiteName.LOCAL_NFO or (number is not None and not _covers_number(hot, site, number)):
            continue
        third_stage = site not in routed or site in RESCUE_SOURCE_IDS
        usable = fields & _TRIGGERED if third_stage else fields
        config = scraping.site_config.get(SiteName(site))
        # 按需站 (javdb) 点名问时也只给得出它声明的字段 (没有简介)
        limits = _field_limits().get(site) if third_stage or (config is not None and config.on_demand) else None
        if any((limits is None or f in limits) and site not in blocked.get(f, ()) for f in usable):
            out.add(site)
    return out


_routers: dict[str, tuple[SiteConfig | None, RoutedCrawler]] = {}
"""(fork) 只用来问 ``accepts`` 的爬虫实例 (不带请求客户端), 站点配置换了重建."""


def _accepts(hot: HotSettings, site: str, query: SearchQuery) -> bool:
    """爬虫自己的 ``accepts``: 返回假的番号引擎跳过它, 点名问也不发请求. 插件与问不了的按收."""
    cls = registry.get(SiteName(site)) if site in SiteName else None
    if cls is None:
        return True
    config = hot.scraping.site_config.get(SiteName(site))
    try:
        cached = _routers.get(site)
        if cached is None or cached[0] is not config:
            cached = _routers[site] = (config, cls(client=cast("HttpClient", None), config=config))
        return cached[1].accepts(query)
    except Exception:
        logger.warning("crawler routing check failed", site=site, number=query.number, exc_info=True)
        return True


def reference_query(meta: Metadata) -> SearchQuery:
    """(fork) 判爬虫收不收这部片用的查询. 参照 (片商、发行商、演员名) 取库里现值: 有的爬虫没有演员名就不收."""
    actors = [FilmActor(name=name) for name in meta.actors or ()]
    partial = AggregatedMetadata(number=meta.number, studio=meta.studio, publisher=meta.publisher, actors=actors)
    return SearchQuery(number=meta.number, content_type=ContentType(meta.content_type), partial_result=partial)


def accepted_sites(hot: HotSettings, meta: Metadata, sites: Iterable[str]) -> set[str]:
    """(fork) ``sites`` 里会为这部片发请求的 (见 ``reference_query``)."""
    query = reference_query(meta)
    return {site for site in sites if _accepts(hot, site, query)}


def snapshot_sites(meta: Metadata) -> set[str]:
    """库里有这次有效快照的站."""
    return {base_site(key) for key in current_sources(meta.raw or {})}


def unanswered_sites(
    outcomes: Iterable[SiteOutcomeRecord], report: Iterable[Mapping[str, Any]], skip_reasons: Mapping[str, str]
) -> set[str]:
    """这次刮削里没有答复的站: 请求失败, 或因熔断 / 预算 / 触发条件没去问. ``report`` 是第三段的 ``rescue_report``."""
    out = {
        base_site(o.site)
        for o in outcomes
        if o.outcome is SiteOutcomeKind.FAILED and o.reason is not None and o.reason not in _NO_SUCH_FILM
    }
    for entry in report:
        status, reason = str(entry["status"]), entry.get("reason")
        failed = status in FAILED_STATUSES and reason is not None and reason not in _NO_SUCH_FILM
        if failed or (status == "skipped" and (reason == FILLED_BY_EARLIER or reason in SKIP_DETAILS_ALL)):
            out.add(base_site(str(entry["site"])))
    return out | {base_site(site) for site in skip_reasons}


async def note_online_scrape(
    repo: Repository,
    hot: HotSettings,
    meta: Metadata,
    payload: ScrapePayload,
    *,
    outcomes: Sequence[SiteOutcomeRecord],
    report: Sequence[Mapping[str, Any]],
    skip_reasons: Mapping[str, str],
    now: datetime | None = None,
) -> None:
    """一次联网刮削写库之后: 更新这部片「哪些站答复过」. 出错只记日志, 不挡刮削."""
    if meta.id is None or not hot.scraping.rescue_auto_retry:
        return
    stamp = now or datetime.now(UTC)
    try:
        with failures.watch("online_check_record", "「哪些站答复过」没记下"):
            need = missing_required(meta, checked_items(hot))
            check = (await repo.online_checks([meta.id])).get(meta.id)
            if not need:
                if check is not None:
                    await repo.delete_online_checks([meta.id])
                return
            limited = bool(payload.only_sites or payload.parts)
            same = check is not None and set(need) <= set(check.items)
            if limited and (not same or not payload.only_sites):
                return  # 没有整部问过的底子, 只补个别站说明不了什么: 留给定时补查
            # (fork) 继承的记录要先去掉作废的站: 下面把 ``checked_at`` 写成现在之后, 盘点就认不出它们了
            voided = _voided_sites(check, (), stamp) if check is not None else set[str]()
            if voided:  # 与盘点同一口径: 别处还有有效答复的不算作废
                answers = await load_movie_answers(sources_runtime.get_store(), [meta.number])
                voided -= _answered(meta, answers)
            known = set(check.sites) - voided if check is not None and same else set[str]()
            sites = accepted_sites(hot, meta, sites_for(hot, ContentType(meta.content_type), need, meta.number))
            silent = unanswered_sites(outcomes, report, skip_reasons) - snapshot_sites(meta)
            asked = {base_site(site) for site in payload.only_sites} if limited else sites
            if not limited:  # 按需站与兜底站整部刮削时不一定轮到: 要有结果或快照才算问过
                heard = {base_site(o.site) for o in outcomes} | snapshot_sites(meta)
                heard |= {base_site(str(e["site"])) for e in report}
                gated = {str(s) for s, cfg in hot.scraping.site_config.items() if cfg.on_demand}
                routed = {str(s) for s in hot.scraping.content_routes.get(ContentType(meta.content_type), ())}
                gated |= sites - (routed - RESCUE_SOURCE_IDS)
                asked = asked - (gated - heard)
            known = (known | (asked - silent)) & sites
            attempts = check.attempts if check is not None else 0
            if voided & (sites - known):  # (fork) 作废的站这次仍没答复: 次数重新算, 原来排满的也能再问
                attempts = 0
            if payload.backfill and silent and silent <= {base_site(site) for site in skip_reasons}:
                attempts = max(attempts - 1, 0)  # 一个请求也没发出去 (预算 / 熔断): 不计次数
            await repo.save_online_checks(
                [
                    OnlineCheck(
                        metadata_id=meta.id,
                        items=[str(item) for item in need],
                        sites=sorted(known),
                        attempts=attempts,
                        queued_at=stamp if check is None or not limited else check.queued_at,
                        checked_at=stamp if known >= sites else None,
                    )
                ]
            )
    except Exception:
        logger.warning("online check record failed", metadata_id=meta.id, exc_info=True)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _due(check: OnlineCheck, now: datetime) -> bool:
    if check.queued_at is None:
        return True
    return now >= _aware(check.queued_at) + RETRY_AFTER[min(max(check.attempts - 1, 0), len(RETRY_AFTER) - 1)]


async def remembered_misses(payload: ScrapePayload, release: str | None) -> frozenset[str]:
    """这次刮削里直接沿用「没有」的站键 (``sources.answered``): 用户手动重刮、不用缓存、离线刮削时不沿用."""
    if payload.recheck_misses or payload.offline or CacheKind.metadata not in payload.use_cache:
        return frozenset()
    answers = await load_movie_answers(sources_runtime.get_store(), [payload.number])
    return known_miss_keys(answers.get(payload.number.upper(), {}), release, datetime.now(UTC))


async def askable_sites(
    hot: HotSettings | None,
    store: SourcesStore | None,
    number: str,
    content_type: ContentType,
    release: str | None,
    sites: Sequence[str],
) -> list[str]:
    """(fork) ``sites`` 里点名问这个番号还有意义的: 去掉答过「没有」且仍有效的; 给了 ``hot`` 时再去掉路由里没有的、按番号前缀不收的."""
    if hot is not None:
        scraping = hot.scraping
        routed = (*scraping.content_routes.get(content_type, ()), *scraping.rescue_routes.get(content_type, ()))
        enabled = {str(site) for site in routed}
        sites = [site for site in sites if site in enabled and _covers_number(hot, site, number)]
    if not sites:
        return []
    answers = await load_movie_answers(store, [number])
    found = answers.get(number.upper(), {})
    missed = {base_site(key) for key in known_miss_keys(found, release, datetime.now(UTC))}
    return [site for site in sites if site not in missed]


def _answered(meta: Metadata, answers: Answers) -> set[str]:
    found = answers.get(meta.number.upper(), {})
    stored = {base_site(key) for key in (meta.raw or {})}
    return stored | {base_site(key) for key, a in found.items() if a.answered(base_site(key))}


def _voided_sites(check: OnlineCheck, answered: Collection[str], now: datetime) -> set[str]:
    """(fork) 这一行记过「答复过」、之后那个站的旧答复被作废 (``answered.ANSWERS_INVALID_BEFORE``: 解析或检索改过), 且别处也没有
    仍然有效的答复的站: 要重新问. 作废时刻还没到的不算: 否则重问过的记录仍早于它, 每轮盘点都再问一次."""
    stamp = check.checked_at or check.queued_at
    if stamp is None:
        return set()
    moment = _aware(stamp)
    return {site for site in check.sites if site not in answered and moment < invalid_before(site) <= now}


class HitTally:
    """(站, 项) → 别的站都没给这一项时, 这个站给了的比例 (分母是它答复过的片)."""

    def __init__(self) -> None:
        self._hits: Counter[tuple[str, CompletenessItem]] = Counter()
        self._asked: Counter[tuple[str, CompletenessItem]] = Counter()

    def add(self, meta: Metadata, answered: Collection[str]) -> None:
        have: dict[str, set[CompletenessItem]] = {}
        for key, snap in current_sources(meta.raw or {}).items():
            if base_site(key) != SiteName.LOCAL_NFO and isinstance(snap, dict):
                have.setdefault(base_site(key), set()).update(snapshot_items(snap))
        total = Counter(item for items in have.values() for item in items)
        for site in answered:
            mine = have.get(site, set())
            for item in ITEM_FIELDS:
                if total[item] - (item in mine) == 0:
                    self._asked[site, item] += 1
                    self._hits[site, item] += item in mine

    def rates(self) -> dict[tuple[str, CompletenessItem], float]:
        return {key: self._hits[key] / count for key, count in self._asked.items()}


UNKNOWN_RATE = 0.5
"""还没有可比数据的 (新接入的站) 按一半算."""


def _login_site(site: str) -> bool:
    """这个站用登录账号访问 (影片或演员爬虫声明了登录探测 / 登录表单)."""
    if site not in SiteName:
        return False
    name = SiteName(site)
    for crawler in (registry.get(name), actor_registry.get(name)):
        if crawler is not None:
            profile = crawler.profile()
            if profile.login_probe is not None or profile.login_form is not None:
                return True
    return False


def daily_shares(hot: HotSettings, sites: Iterable[str]) -> dict[str, int]:
    """发起补问的人填了份额时: 这些站里没设每天上限的登录站 -> 份额. 没填就是空的."""
    run = backfill_run.load()
    if run is None or run.daily_share is None:
        return {}
    out: dict[str, int] = {}
    for site in sites:
        if _login_site(site):
            config = hot.scraping.site_config.get(SiteName(site))
            if config is None or not config.daily_limit:
                out[site] = run.daily_share
    return out


class SiteAllowance:
    """这一轮每个站还能点名几次. 停用 / 熔断 / 判故障 / 近期撞验证的不点名. 补问自己的份额: 站点设了每天上限的最多用掉一半 (正常刮削已用的
    算在内); 没设的登录站, 发起人填了份额的按份额; 每小时上限同样最多一半. 请求间隔由各站限速管."""

    def __init__(
        self,
        hot: HotSettings,
        sessions: SessionStore | None,
        *,
        inflight: Mapping[str, int],
        blocked: Collection[str],
    ) -> None:
        self._hot = hot
        self._sessions = sessions
        self._pending: Counter[str] = Counter(dict(inflight))
        run = backfill_run.load()
        self._login_share = run.daily_share if run is not None else None
        self._blocked = set(blocked) | {state.site for state in anon_walls().status() if state.paused}

    def blocked(self, site: str) -> str | None:
        """这个站现在为什么不点名; ``None`` = 可以."""
        from ..scheduler.site_hold import session_unavailable  # 延迟导入: scheduler 包反过来依赖 handlers

        if site in self._blocked:
            return "paused"
        session = self._sessions.sessions().get(site) if self._sessions is not None else None
        if (
            self._sessions is not None
            and session is not None
            and session_unavailable(session, self._sessions.wall_clock())
        ):
            return "unavailable"
        config = self._hot.scraping.site_config.get(SiteName(site)) if site in SiteName else None
        hourly, daily = (config.hourly_limit, config.daily_limit) if config is not None else (None, None)
        used = (self._sessions.budget_status(site) if self._sessions is not None else None) or (0, 0)
        cost = SITE_REQUESTS_PER_FILM.get(site, REQUESTS_PER_FILM)
        pending = self._pending[site] * cost
        if hourly and used[0] + pending + cost > hourly // 2:
            return "budget"
        if daily:
            if used[1] + pending + cost > daily // 2:
                return "budget"
        elif self._login_share is not None and _login_site(site):
            sent = self._sessions.backfill_sent(site) if self._sessions is not None else 0
            if sent + pending + cost > self._login_share:
                return "budget"
        return None

    def take(self, site: str) -> bool:
        if self.blocked(site) is not None:
            return False
        self._pending[site] += 1
        return True


def _challenged(answers: Answers, now: datetime) -> set[str]:
    """最近一次请求撞上验证 / 登录 / 限速、之后没再答复过的站."""
    answered_at: dict[str, datetime] = {}
    challenged_at: dict[str, datetime] = {}
    for found in answers.values():
        for key, answer in found.items():
            site = base_site(key)
            for moment in (answer.snapshot_at, answer.no_at):
                if moment is not None and (site not in answered_at or moment > answered_at[site]):
                    answered_at[site] = moment
            moment = answer.error_at
            if moment is not None and answer.error_reason in _CHALLENGE_REASONS:
                challenged_at[site] = max(moment, challenged_at.get(site, moment))
    return {
        site
        for site, moment in challenged_at.items()
        if now - moment < CHALLENGE_PAUSE and (site not in answered_at or answered_at[site] < moment)
    }


@dataclass
class Candidate:
    """一部还有站没问过的片."""

    metadata_id: int
    number: str
    content_type: str
    variant: str
    check: OnlineCheck
    todo: set[str]
    """没答复过的站."""
    required: bool
    """缺的项里有必需项."""


@dataclass
class Plan:
    """一次盘点的结果: 哪些片还要问谁."""

    candidates: list[Candidate]
    changed: list[OnlineCheck]
    """内容有变、要写回的记录."""
    stale: set[int]
    """已经不缺项、要删掉的记录."""
    rates: dict[tuple[str, CompletenessItem], float]
    answers: Answers


async def _films(repo: Repository, ids: Sequence[int]) -> AsyncIterator[Metadata]:
    """分批取影片: 原始快照很大, 不一次全载进内存."""
    for chunk in batched(ids, 500, strict=False):
        for meta in await repo.get_metadata_by_ids(chunk):
            yield meta


async def plan_online_checks(repo: Repository, hot: HotSettings, *, store: SourcesStore | None, now: datetime) -> Plan:
    """按库里现状盘点 (只读): 缺项的片、各片还有哪些站没答复过."""
    items = checked_items(hot)
    ids = await repo.list_metadata_ids(missing_items=items, discarded=False) if items else []
    checks = await repo.online_checks()
    answers = await load_movie_answers(store)
    required_items = set(hot.completeness.required)
    plan = Plan([], [], set(checks), {}, answers)
    tally = HitTally()
    async for meta in _films(repo, ids):
        tally.add(meta, _answered(meta, answers))
        need = missing_required(meta, items)
        if meta.id is None or not need:
            continue
        plan.stale.discard(meta.id)
        sites = accepted_sites(hot, meta, sites_for(hot, ContentType(meta.content_type), need, meta.number))
        stored = checks.get(meta.id)
        same = stored is not None and {str(i) for i in need} <= set(stored.items)
        answered = _answered(meta, answers)
        voided = _voided_sites(stored, answered, now) if stored is not None else set[str]()  # (fork)
        known = set(stored.sites) - voided if stored is not None else set[str]()
        known |= answered & sites
        todo = sites - known
        check = OnlineCheck(metadata_id=meta.id, items=[str(item) for item in need], sites=sorted(known & sites))
        if stored is not None and (same or not todo - set(stored.sites)):
            check.attempts, check.queued_at, check.checked_at = stored.attempts, stored.queued_at, stored.checked_at
        if not todo:
            check.checked_at = check.checked_at or now
        else:
            # 核完之后路由里多了没问过的站; (fork) 或记过的答复作废了
            if check.checked_at is not None or voided & todo:
                check.attempts, check.queued_at, check.checked_at = 0, None, None
            required = bool(required_items & set(need))
            film = (meta.id, meta.number, str(meta.content_type), meta.variant or "")
            plan.candidates.append(Candidate(*film, check, todo, required))
        if stored is None or (stored.items, stored.sites, stored.checked_at) != (
            check.items,
            check.sites,
            check.checked_at,
        ):
            plan.changed.append(check)
    plan.rates = tally.rates()
    return plan


def _priority(candidate: Candidate, rates: Mapping[tuple[str, CompletenessItem], float]) -> tuple[bool, float, int]:
    best = max(
        rates.get((site, CompletenessItem(i)), UNKNOWN_RATE) for site in candidate.todo for i in candidate.check.items
    )
    return (not candidate.required, -best, candidate.metadata_id)


async def queue_online_checks(
    repo: Repository,
    hot: HotSettings,
    *,
    now: datetime | None = None,
    limit: int = BATCH,
    sessions: SessionStore | None = None,
    store: SourcesStore | None = None,
) -> int:
    """盘点缺项的片并为还有站没问过的排低优先级补问; 返回排了几部."""
    if not (hot.scraping.rescue_auto_retry or backfill_run.active(hot)):
        return 0
    stamp = now or datetime.now(UTC)
    plan = await plan_online_checks(repo, hot, store=store or sources_runtime.get_store(), now=stamp)
    await repo.delete_online_checks(plan.stale)
    changed = {check.metadata_id: check for check in plan.changed}
    running = await repo.find_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.SCRAPE])
    normal_queued = any(t.status is TaskStatus.QUEUED and t.priority > PRIORITY for t in running)
    mine = [t for t in running if t.priority == PRIORITY]
    inflight = Counter(str(site) for t in mine for site in (t.payload or {}).get("only_sites", ()))
    # 同号已经有任务在排 / 在跑的整部跳过 (同一部片同一站不会重排; 它问到的站下一轮按结果记)
    busy = {str((t.payload or {}).get("number")).upper() for t in running}
    files = await repo.list_media_files(metadata_ids=[c.metadata_id for c in plan.candidates], limit=None)
    with_file = {f.metadata_id for f in files}
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    allowance = SiteAllowance(hot, sessions, inflight=inflight, blocked=faulty | _challenged(plan.answers, stamp))
    room = 0 if normal_queued else max(limit - len(mine), 0)  # 有正常任务排队时让位
    payloads: list[ScrapePayload] = []
    for candidate in sorted(plan.candidates, key=lambda c: _priority(c, plan.rates)):
        check = candidate.check
        if len(payloads) >= room:
            break
        if check.attempts >= MAX_ATTEMPTS or not _due(check, stamp):
            continue
        number = candidate.number
        if candidate.metadata_id not in with_file or number.upper() in busy:
            continue
        sites = [site for site in sorted(candidate.todo) if allowance.take(site)]
        if not sites:
            continue
        payloads.append(
            ScrapePayload(
                number=number,
                content_type=ContentType(candidate.content_type),
                variant=candidate.variant,
                only_sites=sites,
                no_organize=True,
                backfill=backfill_run.active(hot),
                daily_share=daily_shares(hot, sites),
            )
        )
        busy.add(number.upper())
        check.attempts, check.queued_at = check.attempts + 1, stamp
        changed[check.metadata_id] = check
    await repo.save_online_checks(list(changed.values()))
    if payloads:
        with as_system_origin():
            await repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
        logger.info("online checks queued", count=len(payloads))
    return len(payloads)


@dataclass
class SiteProgress:
    site: str
    remaining: int
    asked_today: int
    blocked: str | None


@dataclass
class StoppedCheck:
    metadata_id: int
    number: str
    reasons: dict[str, str]


@dataclass
class BackfillStatus:
    enabled: bool
    running: bool
    daily_share: int | None
    remaining: int
    asked_today: int
    sites: list[SiteProgress]
    stopped: list[StoppedCheck]


INVENTORY_TTL = 60.0
"""状态页的全库盘点隔多少秒重做 (几万部要几秒到几十秒)."""


@dataclass
class _Inventory:
    """状态页要的全库盘点结果."""

    remaining: int
    sites: Counter[str]
    stopped: list[StoppedCheck]
    challenged: set[str]


async def _inventory(
    repo: Repository, hot: HotSettings, store: SourcesStore | None, stamp: datetime, stopped_limit: int
) -> _Inventory:
    plan = await plan_online_checks(repo, hot, store=store, now=stamp)
    stopped: list[StoppedCheck] = []
    for candidate in plan.candidates:
        if candidate.check.attempts < MAX_ATTEMPTS or len(stopped) >= stopped_limit:
            continue
        found = plan.answers.get(candidate.number.upper(), {})
        errors = {base_site(key): a.error_reason or "" for key, a in found.items() if a.error_at is not None}
        reasons = {site: errors.get(site, "") for site in sorted(candidate.todo)}
        stopped.append(StoppedCheck(candidate.metadata_id, candidate.number, reasons))
    sites = Counter(site for c in plan.candidates for site in c.todo)
    return _Inventory(len(plan.candidates), sites, stopped, _challenged(plan.answers, stamp))


class InventoryCache:
    """状态页盘点的短时缓存: 过了时限先给旧数、后台重做; 要查的项或站点设置变了、``clear`` 之后当次重做."""

    def __init__(self) -> None:
        self._entries: WeakKeyDictionary[Repository, tuple[str, float, _Inventory]] = WeakKeyDictionary()
        self._running: dict[tuple[Repository, str, int], asyncio.Task[_Inventory]] = {}
        self._generation = 0
        """``clear`` 的次数: 之前开始的盘点算完不写回."""

    def clear(self) -> None:
        self._generation += 1
        self._entries.clear()

    async def get(
        self, repo: Repository, hot: HotSettings, store: SourcesStore | None, stopped_limit: int
    ) -> _Inventory:
        items = ",".join(str(item) for item in checked_items(hot))
        key = f"{items}|{stopped_limit}|{hot.scraping.model_dump_json()}|{hot.completeness.model_dump_json()}"
        entry = self._entries.get(repo)
        if entry is None or entry[0] != key:
            # shield: 走掉一个请求不取消别人也在等的这次盘点
            return await asyncio.shield(self._start(key, repo, hot, store, stopped_limit))
        if time.monotonic() - entry[1] >= INVENTORY_TTL:
            self._start(key, repo, hot, store, stopped_limit)
        return entry[2]

    def _start(
        self, key: str, repo: Repository, hot: HotSettings, store: SourcesStore | None, stopped_limit: int
    ) -> asyncio.Task[_Inventory]:
        """同一把键正在算的直接用那一次."""
        slot = (repo, key, self._generation)
        task = self._running.get(slot)
        if task is None:
            task = asyncio.create_task(self._compute(key, repo, hot, store, stopped_limit))
            self._running[slot] = task
            task.add_done_callback(lambda done: self._finished(slot, done))
        return task

    def _finished(self, slot: tuple[Repository, str, int], task: asyncio.Task[_Inventory]) -> None:
        self._running.pop(slot, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("backfill inventory failed", exc_info=error)

    async def _compute(
        self, key: str, repo: Repository, hot: HotSettings, store: SourcesStore | None, stopped_limit: int
    ) -> _Inventory:
        generation, started = self._generation, time.monotonic()
        result = await _inventory(repo, hot, store, datetime.now(UTC), stopped_limit)
        if generation == self._generation:
            self._entries[repo] = (key, started, result)
        return result


async def backfill_status(
    repo: Repository,
    hot: HotSettings,
    *,
    store: SourcesStore | None,
    sessions: SessionStore | None = None,
    now: datetime | None = None,
    stopped_limit: int = 200,
    cache: InventoryCache | None = None,
) -> BackfillStatus:
    """补问的现状 (只读). 「今天」按最近 24 小时内排过的记录算. ``cache`` 给了时全库盘点的部分可能是一分钟前的."""
    stamp = now or datetime.now(UTC)
    if cache is None:
        inventory = await _inventory(repo, hot, store, stamp, stopped_limit)
    else:
        inventory = await cache.get(repo, hot, store, stopped_limit)
    asked: Counter[str] = Counter()
    payloads = await repo.task_payloads_since(TaskType.SCRAPE, PRIORITY, stamp - timedelta(days=1))
    for payload in payloads:
        asked.update(str(site) for site in payload.get("only_sites", ()))
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    allowance = SiteAllowance(hot, sessions, inflight={}, blocked=faulty | inventory.challenged)
    run = backfill_run.load()
    remaining = inventory.sites
    return BackfillStatus(
        enabled=hot.scraping.online_backfill,
        running=run is not None,
        daily_share=run.daily_share if run is not None else None,
        remaining=inventory.remaining,
        asked_today=len(payloads),
        sites=[
            SiteProgress(site, remaining[site], asked[site], allowance.blocked(site))
            for site in sorted(set(remaining) | set(asked))
        ],
        stopped=inventory.stopped,
    )


async def retry_stopped_checks(repo: Repository) -> int:
    """次数用完停下的记录清零次数; 返回条数."""
    rows = [row for row in (await repo.online_checks()).values() if row.checked_at is None]
    stopped = [row for row in rows if row.attempts >= MAX_ATTEMPTS]
    if stopped:  # Q491: 清零前的次数记下来
        logger.info(
            "online check attempts cleared",
            count=len(stopped),
            previous=[f"{row.metadata_id}:{row.attempts}" for row in stopped],
        )
    for row in stopped:
        row.attempts, row.queued_at = 0, None
    await repo.save_online_checks(stopped)
    return len(stopped)
