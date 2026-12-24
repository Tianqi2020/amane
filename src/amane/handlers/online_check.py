"""缺必需项的影片: 记下哪些站答复过, 还有站没答复的自动联网补查 (fork 自有; 表见 ``db/online_check_models.py``).

离线重算按新规则算出的必需项可能变空, 之后新接入的站也从没问过库里的旧片, 而离线重算不联网, 按需站与兜底站的缺口没有别的机制会补. 只看快照会把
这些片当成「来源没有」. 这里每部缺必需项的片记一行, 所有能给这一项的站都答复过才算核完, 没核完的缺项完整度判「没刮到」:

- 记录 (``note_online_scrape``): 每次联网刮削写库后更新. 站取到快照或明确答复查无此片算答复过; 请求失败、熔断 / 预算跳过、按需站没轮到问的不算.
  只补抓个别站的刮削只加上点名的站. 必需项补齐就删掉这一行;
- 补查 (``queue_online_checks``, 挂在 ``handlers/rescue_backoff.py`` 的定时检查上): 没有记录、出现记录里没有的缺项、或路由里多了没答复过的站时, 排一次
  联网刮削 (复用库里快照, 不整理, 低优先级). 上次问过仍有站没答复的, 按 ``RETRY_AFTER`` 间隔再排, 并点名这些按需站; 满 ``MAX_ATTEMPTS`` 次算核完.

开关沿用 ``scraping.rescue_auto_retry``. 弃置的片、暂停处理的片、必需项全部锁定的片不补查.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..aggregate.on_demand_gate import FILLED_BY_EARLIER, TRIGGER_FIELDS
from ..aggregate.reconcile import base_site
from ..aggregate.stale import current_sources
from ..crawlers.site_roles import builtin_descriptors
from ..db.completeness import CompletenessState, evaluate
from ..db.models import TaskStatus
from ..db.online_check_models import OnlineCheck
from ..db.repos.rescue_failures import FAILED_STATUSES
from ..db.task_group_context import as_system_origin
from ..enums import CompletenessItem, MetadataField, SiteName, TaskType
from ..net.anon_wall import SKIP_DETAILS_ALL
from ..net.errors import FailureReason
from ..observability import SiteOutcomeKind
from ..parsing import ContentType
from .models import ScrapePayload

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from typing import Any

    from ..config.manager import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..observability import SiteOutcomeRecord

logger = structlog.get_logger(__name__)

RETRY_AFTER: tuple[timedelta, ...] = (timedelta(days=1), timedelta(days=3), timedelta(days=7))
"""第 n 次补查后仍有站没答复, 隔多久再排; 超过档数沿用最后一档."""
MAX_ATTEMPTS = 4
BATCH = 40
"""每轮最多排多少部."""
PRIORITY = -2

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
}
"""检查项对应的字段; 评分不在内 (各站评分只参与综合评分, 不为它补查)."""
_TRIGGERED: frozenset[MetadataField] = frozenset().union(*TRIGGER_FIELDS.values())
"""第三段会因为它空着就去问按需站的字段; 别的字段要点名才问."""
_NO_SUCH_FILM = frozenset(
    {FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA, FailureReason.CRAWLER_UNAVAILABLE}
)
"""站点记成失败, 但不是「没答复」: 站里没有这部片 / 这个来源没装."""


@cache
def _field_limits() -> dict[str, frozenset[str]]:
    """来源声明的「只补这些字段」; 没声明的站什么都能给."""
    return {d.id: frozenset(d.rescue_fields) for d in builtin_descriptors() if d.rescue_fields}


def missing_required(meta: Metadata, required: Collection[CompletenessItem]) -> list[CompletenessItem]:
    """必需项里条目空着、又没锁定的. 图片只看有没有地址 (下载不到由图片自己的补抓处理)."""
    states = evaluate(meta)
    return [
        item
        for item, field in ITEM_FIELDS.items()
        if item in required and states[item] is not CompletenessState.PRESENT and field not in meta.locked_fields
    ]


def sites_for(hot: HotSettings, content_type: ContentType, items: Iterable[CompletenessItem]) -> set[str]:
    """这个类型的路由与兜底路由里, 能给出 ``items`` 中任一项的站."""
    scraping = hot.scraping
    fields = {ITEM_FIELDS[item] for item in items}
    blocked = {f: {str(s) for s in sites} for f, sites in scraping.field_blacklist.items()}
    out: set[str] = set()
    for site in map(
        str, (*scraping.content_routes.get(content_type, ()), *scraping.rescue_routes.get(content_type, ()))
    ):
        limits = _field_limits().get(site)
        if site != SiteName.LOCAL_NFO and any(
            (limits is None or f in limits) and site not in blocked.get(f, ()) for f in fields
        ):
            out.add(site)
    return out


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
            need = missing_required(meta, hot.completeness.required)
            check = (await repo.online_checks([meta.id])).get(meta.id)
            if not need:
                if check is not None:
                    await repo.delete_online_checks([meta.id])
                return
            limited = bool(payload.only_sites or payload.parts)
            same = check is not None and set(need) <= set(check.items)
            if limited and (not same or not payload.only_sites):
                return  # 没有整部问过的底子, 只补个别站说明不了什么: 留给定时补查
            known = set(check.sites) if check is not None and same else set[str]()
            sites = sites_for(hot, ContentType(meta.content_type), need)
            silent = unanswered_sites(outcomes, report, skip_reasons) - snapshot_sites(meta)
            asked = {base_site(site) for site in payload.only_sites} if limited else sites
            known = (known | (asked - silent)) & sites
            await repo.save_online_checks(
                [
                    OnlineCheck(
                        metadata_id=meta.id,
                        items=[str(item) for item in need],
                        sites=sorted(known),
                        attempts=check.attempts if check is not None else 0,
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


def _sites_to_name(
    hot: HotSettings, meta: Metadata, need: Collection[CompletenessItem], check: OnlineCheck, sites: Collection[str]
) -> list[str]:
    """补查时要点名的按需站: 第三段不会为这几项去问它, 或上次整部刮削没轮到问它."""
    if check.queued_at is None and {ITEM_FIELDS[item] for item in need} <= _TRIGGERED:
        return []
    on_demand = {str(site) for site, cfg in hot.scraping.site_config.items() if cfg.on_demand}
    return sorted((on_demand & set(sites)) - set(check.sites) - snapshot_sites(meta))


async def queue_online_checks(
    repo: Repository, hot: HotSettings, *, now: datetime | None = None, limit: int = BATCH
) -> int:
    """为还有站没答复过的缺必需项影片排联网刮削; 返回排了几部."""
    if not hot.scraping.rescue_auto_retry:
        return 0
    stamp = now or datetime.now(UTC)
    required = [item for item in hot.completeness.required if item in ITEM_FIELDS]
    ids = await repo.list_metadata_ids(missing_items=required, discarded=False) if required else []
    on_hold = await repo.held_metadata_ids(ids)  # 暂停处理的只记「没核完」, 不查也不计次数
    checks = await repo.online_checks()
    await repo.delete_online_checks(set(checks) - set(ids))
    running = await repo.find_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.SCRAPE])
    busy = {str((task.payload or {}).get("number")).upper() for task in running}
    changed: list[OnlineCheck] = []
    payloads: list[ScrapePayload] = []
    for meta in await repo.get_metadata_by_ids(ids):
        need = missing_required(meta, required)
        if meta.id is None or not need:
            continue
        sites = sites_for(hot, ContentType(meta.content_type), need)
        check, reopened = _open_check(checks.get(meta.id), meta.id, need, sites)
        if check is None:
            continue
        if check.attempts >= MAX_ATTEMPTS and _due(check, stamp):
            check.sites, check.checked_at = sorted(sites), stamp
            changed.append(check)
            continue
        if len(payloads) < limit and _due(check, stamp) and meta.id not in on_hold and meta.number.upper() not in busy:
            payloads.append(
                ScrapePayload(
                    number=meta.number,
                    content_type=ContentType(meta.content_type),
                    variant=meta.variant or "",
                    fresh_sites=_sites_to_name(hot, meta, need, check, sites),
                    no_organize=True,
                )
            )
            check.attempts, check.queued_at = check.attempts + 1, stamp
            reopened = True
        if reopened:
            changed.append(check)
    await repo.save_online_checks(changed)
    if payloads:
        with as_system_origin():
            await repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
        logger.info("online checks queued", count=len(payloads))
    return len(payloads)


def _open_check(
    check: OnlineCheck | None, metadata_id: int, need: Sequence[CompletenessItem], sites: Collection[str]
) -> tuple[OnlineCheck | None, bool]:
    """还没核完的记录 (没有就新建, 出现新的缺项或没答复过的站就重新打开), 以及是不是刚打开的; 已核完返回 ``None``."""
    items = [str(item) for item in need]
    if check is None or not set(items) <= set(check.items):
        return OnlineCheck(metadata_id=metadata_id, items=items), True
    if check.checked_at is None:
        return check, False
    if set(sites) <= set(check.sites):
        return None, False
    return OnlineCheck(metadata_id=metadata_id, items=items, sites=list(check.sites)), True
