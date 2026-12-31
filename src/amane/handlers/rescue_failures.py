"""兜底站失败的记录与恢复后自动补抓 (fork 自有, 台账 Q214; 表见 ``db/rescue_failure_models.py``).

刮削结束时把第三段 (兜底来源 / 按需站) 的逐站结果交给 ``record_rescue_report``: 失败 (``failed`` / ``timeout``, 查无此片不算) 记一行
(影片, 站), 站点之后对这部片有答复就解决它; 同时数站点连续失败几部片, 达到 ``scraping.rescue_fault_threshold`` 判故障, 故障后首次有答复
算恢复. 恢复时 (``scraping.rescue_auto_retry`` 开) 为该站未解决的失败排只补抓这个站的刮削 (``only_sites``, 不整理):

- 只补当时失败时影片仍空着、且该站能补的字段 (``wanted``) 现在仍空的片 (駿河屋没给出演者就不为演员补抓);
- 只因共演缺口请求的 (``costar_only``) 恢复时不补抓, 由 ``rescue_backoff`` 按退避与次数上限补抓; (fork) 其中按现行规则已经不会去问的直接结案
  (``resolve_never_asked``);
- 每部片每站最多 ``rescue_retry_max`` 次, 一次最多 ``rescue_retry_batch`` 部.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures  # (fork)
from ..aggregate.costar_gate import COMPLETE_CAST_SITES, NOT_FULL_CAST  # (fork)
from ..aggregate.engine import ARCHIVE_RESCUE_SITES  # (fork)
from ..crawlers.site_roles import RESCUE_SOURCE_IDS  # (fork)
from ..db.models import TaskStatus  # (fork)
from ..db.repos import RescueOutcome, RescueRecordResult
from ..db.repos.rescue_failures import FAILED_STATUSES, NAMED_ASK
from ..db.task_group_context import as_system_origin
from ..enums import MetadataField, TaskType
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason
from ..observability import SiteOutcomeKind, current
from ..parsing import ContentType
from ..rescue_permanent import is_permanent_row
from .models import ScrapePayload

logger = structlog.get_logger()

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from ..config.manager import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..db.rescue_failure_models import RescueFailure
    from ..observability import SiteOutcomeRecord

COSTAR_TRIGGER = "costar_gap"


INCOMPLETE_FIELD = "incomplete"
"""``wanted`` 里的特殊值 (``handlers/archive_gap.py``): 没做完的存档剧照兜底, 不看影片字段是否为空."""
ANY_FIELD = "*"
"""``wanted`` 里的通配: 回填的历史失败不知道当时要补哪些字段, 影片有任何一项关键字段仍空就算值得补抓."""
_ANY_FIELDS = (
    MetadataField.TITLE,
    MetadataField.PLOT,
    MetadataField.ACTORS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.SERIES,
    MetadataField.TAGS,
    MetadataField.POSTER_URLS,
    MetadataField.THUMB_URLS,
)


def empty_wanted_fields(meta: Metadata, fields: Sequence[str]) -> list[str]:
    """``fields`` (``MetadataField`` 的值, ``*`` = 任一关键字段) 里这部片现在仍为空的."""
    if ANY_FIELD in fields:
        fields = [str(f) for f in _ANY_FIELDS]
    # (fork) 没做完的存档剧照兜底、点名问的站: 失败行没解决就一直算还缺
    open_ = [name for name in fields if name in (INCOMPLETE_FIELD, NAMED_ASK)]
    empty: dict[str, bool] = {
        MetadataField.TITLE: not meta.title,
        MetadataField.PLOT: not meta.plot,
        MetadataField.ACTORS: not meta.actors,
        MetadataField.DIRECTORS: not meta.directors,
        MetadataField.TAGS: not meta.tags,
        MetadataField.SERIES: not meta.series,
        MetadataField.RELEASE: not meta.release,
        MetadataField.RUNTIME: not meta.runtime,
        MetadataField.PUBLISHER: not meta.publisher,
        MetadataField.STUDIO: not meta.studio,
        MetadataField.POSTER_URLS: not meta.poster_urls,
        MetadataField.THUMB_URLS: not meta.thumb_urls,
        MetadataField.TRAILER_URLS: not meta.trailer_urls,
        MetadataField.EXTRAFANART: not any(meta.extrafanart_urls.values()),
    }
    return [name for name in fields if name in open_ or empty.get(name, False)]


def outcomes_from_report(
    report: Sequence[Mapping[str, Any]],
    rescue_fields: Mapping[str, Any],
    meta: Metadata,
    named: Collection[str] = (),
) -> list[RescueOutcome]:
    """任务结果里的 ``rescue_report`` → 逐站结果. ``wanted``: 该站能补的字段里这部片这次结束仍为空的 (取不到时只能是它们没补上)."""
    out: list[RescueOutcome] = []
    for entry in report:
        site = str(entry["site"]).split(":", 1)[0]
        triggers = [str(t) for t in entry.get("triggers") or ()]
        allowed = sorted(
            str(f) for f in rescue_fields.get(entry["site"], ())
        )  # 集合来的取值要排序: 否则 wanted 顺序不稳定
        status, reason = str(entry["status"]), entry.get("reason")
        if status in FAILED_STATUSES and not reason:
            # 站点答复了 (200) 但没有数据、也没有失败原因: 是「查无此片」, 不是请求失败 (台账 Q214 复审 B2)
            status = "not_found"
        asked = site in named  # (fork) 点名问的: 记号进 wanted, 不算「只因共演缺口」(两个补抓入口都要排它)
        out.append(
            RescueOutcome(
                site=site,
                status=status,
                reason=reason,
                wanted=(*empty_wanted_fields(meta, allowed), *([NAMED_ASK] if asked else ())),
                costar_only=triggers == [COSTAR_TRIGGER] and not asked,
            )
        )
    return out


_DEFINITE_MISS = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""站点答复了「没有这部片」的原因, 与第三段同一口径 (``aggregate/engine.py`` 的 ``_DEFINITE_MISS``)."""


def named_site_answers(
    only_sites: Collection[str], outcomes: Iterable[SiteOutcomeRecord], report: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """点名补抓的按需站走主路由, 第三段报告里没有它: 它答复了 (取到 / 查无此片) 就补一条, 失败行据此结案.
    不补的话失败行永远未解决, 每到退避时间就把同一页再抓一次."""
    reported = {str(entry["site"]).split(":", 1)[0] for entry in report}
    out: list[dict[str, Any]] = []
    for outcome in outcomes:
        site = outcome.site.split(":", 1)[0]
        if site not in only_sites or site in reported:
            continue
        if outcome.outcome is SiteOutcomeKind.OK:
            out.append({"site": outcome.site, "status": "unused"})
        elif outcome.reason in _DEFINITE_MISS:
            out.append({"site": outcome.site, "status": "not_found"})
    return out


async def record_rescue_report(
    repo: Repository,
    hot: HotSettings,
    meta: Metadata,
    task_id: int | None,
    report: Sequence[Mapping[str, Any]],
    rescue_fields: Mapping[str, Any],
    named: Collection[str] = (),
) -> RescueRecordResult:
    """记录失败 / 解决 / 站点健康; 站点恢复且开了自动补抓时排补抓. 出错只记日志, 不挡刮削."""
    if meta.id is None or not report:
        return RescueRecordResult()
    try:
        outcomes = outcomes_from_report(report, rescue_fields, meta, named)
        result = await repo.record_rescue_outcomes(
            meta.id, task_id, outcomes, fault_threshold=hot.scraping.rescue_fault_threshold
        )
        await resolve_filled_elsewhere(repo, hot, [meta.id])  # (fork) 想补的字段已被别的站补齐的失败行标成已解决
        # (fork) 现行规则下不会再问的共演失败行结案; 这次刚问过 (失败了) 的站不结
        just_failed = {outcome.site for outcome in outcomes if outcome.status in FAILED_STATUSES}
        just_skipped = {o.site for o in outcomes if o.status == "skipped" and o.reason in _COSTAR_SKIP_REASONS}
        await resolve_never_asked(repo, hot, [meta.id], just_failed=just_failed, just_skipped=just_skipped)
        for site in result.faulty_sites:
            current().warning("rescue site judged faulty", site=site, threshold=hot.scraping.rescue_fault_threshold)
        for site in result.recovered_sites:
            queued = await schedule_recovered_retries(repo, hot, site) if hot.scraping.rescue_auto_retry else 0
            current().info("rescue site recovered", site=site, retries_queued=queued)
        if hot.scraping.rescue_auto_retry:
            # (fork, Q229) 浏览器暂停期间记下的失败行 (没发请求, 站点健康也没动过): 该站首次有答复 (= 暂停解除或根本没问题) 就补抓它们.
            for site in result.answered_sites:
                if site in result.recovered_sites:
                    continue  # 上面已经按整站恢复排过
                queued = await schedule_recovered_retries(repo, hot, site, reason=BROWSER_PAUSED_DETAIL)
                if queued:
                    current().info("rescue paused rows requeued", site=site, retries_queued=queued)
        return result
    except Exception:
        current().error("rescue failure record failed", metadata_id=meta.id, exc_info=True)
        return RescueRecordResult()


async def schedule_recovered_retries(
    repo: Repository, hot: HotSettings, site: str, *, reason: str | None = None
) -> int:
    """为 ``site`` 未解决的失败排只补抓它的刮削 (不整理); 返回排了几部. ``reason`` 给出时只补这个失败原因的行."""
    if hot.scraping.rescue_retry_max <= 0:
        return 0
    rows = await repo.unresolved_rescue_failures(site, reason=reason)
    # (fork) 已经排着会问到这个站的同号任务 (退避重试刚排的补抓, 或整片刮削) 就不再排.
    # 只看排队中的: 本函数在一个正在跑的刮削里调用.
    queued = await scrape_numbers_in_queue(repo, statuses=(TaskStatus.QUEUED,)) if rows else {}
    payloads: list[ScrapePayload] = []
    picked: list[int] = []
    for row in rows:
        if row.id is None or row.costar_only or row.retries >= hot.scraping.rescue_retry_max:
            continue
        if is_permanent_row(row.status):
            continue  # (fork) 固定失败不自动补抓
        if reason is not None and row.last_retry_at is not None and row.last_retry_at >= row.last_failed_at:
            continue  # 按原因补抓可能频繁触发: 上一次补抓排了还没跑完 (之后没有新失败) 的行不重复排
        meta = await repo.get_metadata(row.metadata_id)
        if meta is None or meta.discarded_at is not None or not empty_wanted_fields(meta, row.wanted):
            continue
        if site_queued(queued, meta.number, site):  # (fork)
            continue
        payloads.append(
            ScrapePayload(
                number=meta.number,
                content_type=ContentType(meta.content_type),
                variant=meta.variant or "",
                fresh_sites=[site],
                only_sites=[site],
                no_organize=True,
                ask_named=NAMED_ASK in row.wanted,  # (fork)
            )
        )
        picked.append(row.id)
        if len(payloads) >= hot.scraping.rescue_retry_batch:
            break
    if not payloads:
        return 0
    with as_system_origin():
        await repo.create_tasks(TaskType.SCRAPE, payloads)
    await repo.mark_rescue_retried(picked)
    return len(payloads)


# --- (fork) 队列里已有哪些番号的刮削 (两个自动补抓入口与恢复补抓共用) ---


def fold_number(number: str) -> str:
    return number.strip().upper()


async def scrape_numbers_in_queue(
    repo: Repository, *, statuses: Collection[TaskStatus] = (TaskStatus.QUEUED, TaskStatus.RUNNING)
) -> dict[str, set[frozenset[str]]]:
    """``statuses`` 里的刮削任务: 番号 (折叠大小写) -> 各任务限定的站 (``only_sites``; 空集 = 整片刮削)."""
    tasks = await repo.find_tasks(statuses=list(statuses), task_types=[TaskType.SCRAPE])
    out: dict[str, set[frozenset[str]]] = {}
    for task in tasks:
        payload = task.payload or {}
        if number := payload.get("number"):
            out.setdefault(fold_number(str(number)), set()).add(frozenset(payload.get("only_sites") or ()))
    return out


def site_queued(queue: Mapping[str, Collection[frozenset[str]]], number: str, site: str) -> bool:
    """队列里这个番号的任务会不会问到 ``site``: 整片刮削, 或限定的站里有它. 只补别的站的不算."""
    return any(not sites or site in sites for sites in queue.get(fold_number(number), ()))


# --- (fork) 按现行规则已经不会去问的共演失败行结案 ---
# 这些站只因共演缺口触发时不再请求 (``skipped``), 旧的失败行补抓跑完也结不了案, 会一直重排空跑.
# 接入点: 启动时全库一次 (``bootstrap``)、每次 ``record_rescue_report`` 之后对这部片、退避重试每轮排之前 (``rescue_backoff``).

NEVER_ASKED = "never_asked"
COSTAR_ARCHIVE = "costar_archive"
"""只因共演缺口时不查存档站的跳过原因 (``aggregate/engine.py`` 的 ``_collect_rescue`` 里是字面量)."""
_COSTAR_SKIP_REASONS = frozenset({COSTAR_ARCHIVE, NOT_FULL_CAST})


def is_never_asked(row: RescueFailure, hot: HotSettings) -> bool:
    """只因共演缺口记下的失败行, 按现行规则这个站已经不会为它请求. 判据照 ``aggregate/engine.py`` 的 ``_collect_rescue`` 里
    ``only_costar`` 的两处跳过 (``costar_archive`` / ``NOT_FULL_CAST``); 按需站的取法照 ``handlers/scrape.py``. 点名问的行不算."""
    if not row.costar_only or NAMED_ASK in row.wanted:
        return False
    if row.site in ARCHIVE_RESCUE_SITES:
        return True
    if not hot.scraping.costar_gap_narrow or row.site in COMPLETE_CAST_SITES:
        return False
    config = hot.scraping.site_config.get(row.site)
    on_demand = config is not None and config.on_demand and row.site not in RESCUE_SOURCE_IDS
    return not on_demand


async def resolve_never_asked(
    repo: Repository,
    hot: HotSettings,
    metadata_ids: Collection[int] | None = None,
    *,
    just_failed: Collection[str] = (),
    just_skipped: Collection[str] = (),
) -> int:
    """把 ``is_never_asked`` 的未解决失败行标成已解决; 返回行数. 出错只记日志.

    ``just_failed``: 这次刮削刚问过且失败的站, 不结. 有用户采纳过的共演的片也不结 (开着 ``costar_supplement`` 时):
    采纳的人不在名单里的那次, 引擎照样请求这些站 (``only_costar`` 要求 ``not approved_missing``).
    ``just_skipped``: 这次引擎按收窄规则跳过的站, 已经证明不会问, 不受采纳共演的保护 (仍要满足 ``is_never_asked``:
    ``cache_only`` 时给得出完整名单的站也会报 ``NOT_FULL_CAST``, 它们不结)."""
    try:
        with failures.watch("rescue_never_asked", "不会再问的兜底失败行没结案"):
            rows = [
                row
                for row in await repo.unresolved_rescue_failures(metadata_ids=metadata_ids)
                if row.id is not None and row.site not in just_failed and is_never_asked(row, hot)
            ]
            if hot.scraping.costar_supplement:
                films = dict.fromkeys(row.metadata_id for row in rows if row.site not in just_skipped)
                approved = {film for film in films if await repo.approved_costar_names(film)}
                rows = [row for row in rows if row.site in just_skipped or row.metadata_id not in approved]
            count = await repo.resolve_rescue_failures([row.id for row in rows if row.id is not None], NEVER_ASKED)
            if count:
                logger.info("never asked rescue failures closed", count=count, sites=sorted({row.site for row in rows}))
            return count
    except Exception:
        logger.warning("resolve never asked rescue failures failed", exc_info=True)
        return 0


# --- (fork) 想补的字段已被别的站补齐的失败行标成已解决 ---
# 不标的话任务页「兜底站失败」徽标与筛选永远算着这些行. 判据同站点缺口接口: ``wanted`` 里每个字段都已有值才算; ``wanted`` 为空的行不动.
# 接入点: 启动时全库跑一次 (``bootstrap``), 每次刮削写库后对这部片跑一遍 (``record_rescue_report``). 撤销: ``revert_filled_elsewhere``.

FILLED_ELSEWHERE = "filled_elsewhere"


async def resolve_filled_elsewhere(
    repo: Repository, hot: HotSettings, metadata_ids: Collection[int] | None = None
) -> int:
    """把「想补的字段都已有值」的未解决失败行标成已解决; 返回行数. 设置 ``scraping.rescue_resolve_filled`` 关闭时不做;
    只共演缺口触发的行 (``costar_only``, 缺的是共演名单不是字段) 不动. 出错只记日志."""
    if not hot.scraping.rescue_resolve_filled:
        return 0
    try:
        with failures.watch("rescue_resolve", "兜底失败行自动结案没做成"):
            rows = [
                row for row in await repo.unresolved_rescue_failures(metadata_ids=metadata_ids) if not row.costar_only
            ]
            done: list[int] = []
            by_meta: dict[int, list[int]] = {}
            for row in rows:
                if row.wanted and row.id is not None:
                    by_meta.setdefault(row.metadata_id, []).append(row.id)
            wanted_of = {row.id: row.wanted for row in rows}
            metas = {m.id: m for m in await repo.get_metadata_by_ids(list(by_meta))}
            for metadata_id, ids in by_meta.items():
                meta = metas.get(metadata_id)
                if meta is None:
                    continue
                done.extend(i for i in ids if not empty_wanted_fields(meta, list(wanted_of[i])))
            return await repo.resolve_rescue_failures(done, FILLED_ELSEWHERE)
    except Exception:
        logger.warning("resolve filled rescue failures failed", exc_info=True)
        return 0


async def revert_filled_elsewhere(repo: Repository, ids: Collection[int] | None = None) -> int:
    """撤销: ``resolved_by='filled_elsewhere'`` 的行恢复成未解决."""
    return await repo.reopen_rescue_failures(FILLED_ELSEWHERE, ids)
