"""(fork) 「暂时找不到 (无源)」的盘点与自动再试 (判定见 ``source_gap_classify.py``, 表见 ``db/source_gap_models.py``).

- 盘点 (``scan_source_gaps``, 离线): 缺项的片逐项归类, 只写 ``source_gaps``. 装上后每个代码版本自动跑一次 (任务 ``SOURCE_GAP_SCAN``),
  之后挂在每小时的定时检查上做增量, 联网刮削写库后只重判这一部 (``note_source_gaps``). 整表删掉重跑结果相同 (再试记账除外).
- 自动再试 (``queue_source_gap_retries``): 起因 = 新接了能给这一项的站或资源兜底 / 某站解析或检索改了 (只点名受影响的站) / 按时间
  慢慢再试 (最多 ``MAX_TIMER_RETRIES`` 次) / 暂时失败按 ``retry_steps.BACKOFF`` (1、6、24 小时) 再试, 三档用完
  同样停止按时间再试 / 点了「全部再试」. 与缺项补问共用队列规矩, 不另立限速: 优先级 ``PRIORITY``, 有正常刮削排队时
  不排, 补问与再试在途合计不超过 ``BATCH`` 部, 站点预算与停用 / 熔断 / 撞验证走同一个 ``SiteAllowance``; 弃置片不排, 没有文件的片只记不排.
- 第一次盘点只记现状: 记下的 ``considered`` 就是当时的候选, 时间从记下起算, 所以什么都不会立刻触发.
  例外: 取自旧 NFO 的简介 (完整度算「有」, 这里仍当缺) 没问过或「没有」已作废的站不记进 ``considered``, 下一轮就排.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

import structlog

from .. import failures
from ..aggregate.reconcile import base_site
from ..aggregate.rescue import runtime_unmatched
from ..aggregate.stale import current_sources
from ..build_info import code_version
from ..crawlers.models import FileDuration
from ..crawlers.number_routing import is_mgs_number
from ..db.completeness import CompletenessState, downloaded_items, evaluate, resource_keys, snapshot_items
from ..db.models import TaskStatus
from ..db.source_gap_models import SourceGap
from ..db.task_group_context import as_system_origin
from ..enums import CompletenessItem, SiteName, TaskType
from ..media.fetch_backoff import pending_backoff
from ..media.rejections import NEW_PLACEHOLDER_DAYS, NEW_RELEASE_DAYS, RETRY_DAYS
from ..parsing import ContentType
from ..parsing.duration import MGS_RUNTIME_SITES
from ..release_version.service import load_file_facts_many
from ..sources import gap_reads
from ..sources import runtime as sources_runtime
from ..sources.answered import load_movie_answers, miss_ttl
from . import backfill_run
from .models import ScrapePart, ScrapePayload, SourceGapScanPayload, SourceGapScanResult
from .online_check import (
    BATCH,
    PRIORITY,
    REQUESTS_PER_FILM,
    SITE_REQUESTS_PER_FILM,
    SiteAllowance,
    _challenged,
    daily_shares,
)
from .protocol import TaskHandler, TaskResult
from .retry_steps import BACKOFF
from .source_gap_classify import (
    FAILED,
    NOSOURCE,
    PARTIAL,
    PENDING,
    PRESENT,
    RESOURCE_PREFIX,
    SITE_FAILED,
    UNADOPTED,
    FilmFacts,
    ItemGap,
    classify,
    managed_items,
    wanted_urls,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ..config.manager import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..net.site_session import SessionStore
    from ..sources.answered import Answers
    from ..sources.store import SourcesStore

logger = structlog.get_logger(__name__)

__all__ = ["SourceGapScanHandler", "queue_source_gap_retries", "scan_source_gaps"]

MAX_TIMER_RETRIES = 3
"""按时间再试最多几次 (用户 2026-12-27 同意; 「3」是我们拟的). 来源变化与手动再试不计次数."""
IMAGE_BATCH = 20
"""每轮只为重下失效地址排的片最多几部 (同 ``actor_image_retry.BATCH``)."""
FOUND_KEEP = timedelta(days=90)

WAITING = "waiting"
FOUND = "found"
NO_URL = "no_url"
DEAD_URLS = "dead_urls"
CAUSE_NEW_SOURCE = "new_source"
CAUSE_RULE_CHANGE = "rule_change"
CAUSE_TIMER = "timer"
CAUSE_MANUAL = "manual"
CAUSE_MANUAL_REQUESTED = "manual_requested"
_OPEN = (NOSOURCE, PARTIAL)
_LIVE = (NOSOURCE, PARTIAL, WAITING)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def timer_interval(kind: str | None, release: str | None, now: datetime) -> timedelta:
    """按时间再试的间隔, 沿用现有数字: 没有地址的同「查无」记忆 (新片 3 天, 其余 60 天); 地址不能用的同占位图 (新片 3 天, 老片 30 天)."""
    if kind != DEAD_URLS:
        return miss_ttl(release, now)
    try:
        released = datetime.fromisoformat((release or "")[:10]).date()
    except ValueError:
        return timedelta(days=NEW_PLACEHOLDER_DAYS)
    days = NEW_PLACEHOLDER_DAYS if (now.date() - released).days <= NEW_RELEASE_DAYS else RETRY_DAYS
    return timedelta(days=days)


def timer_due_at(row: SourceGap, release: str | None, now: datetime) -> datetime | None:
    """下一次按时间再试的时刻; 次数用完或不在「找不到」状态为 ``None``."""
    if row.state not in _OPEN or row.auto_retries >= MAX_TIMER_RETRIES:
        return None
    base = _aware(row.last_retry_at or row.classified_at)
    return base + timer_interval(row.kind, release, now)


def failed_due_at(
    row: SourceGap, gap: ItemGap, rescue: Collection[str] = (), held: datetime | None = None
) -> datetime | None:
    """暂时失败的下一次再试时刻: 距这次失败 (或上次再试、开始记录) 满当前这一档; 三档用完为 ``None``.

    只看这里要做的事 (``failed_targets``: 要再问的站、要重下的地址); 只剩兜底补抓的站时没有要做的, 也是 ``None``.
    ``held`` 是要重下的地址最早放行的时刻 (``address_held_until``): 只重下图片时取两者较晚的, 免得排了任务却没发请求还计次."""
    if row.state != WAITING or gap.state != FAILED or row.failed_retries >= len(BACKOFF):
        return None
    keys, redownload = failed_targets(gap, rescue)
    if not keys and not redownload:
        return None
    moments = [row.classified_at, row.last_retry_at]
    moments += [s.at for s in gap.sites if s.site in keys and s.outcome in ("failed", "not_sent")]
    if redownload:
        moments += [u.at for u in gap.urls if u.state == "transient"]
    due = max(_aware(m) for m in moments if m is not None) + BACKOFF[row.failed_retries]
    return max(due, _aware(held)) if held is not None and not keys else due


async def address_held_until(store: SourcesStore | None, gap: ItemGap, now: datetime) -> datetime | None:
    """这一项要重下的地址是否全被各自的再试间隔挡着 (``media/fetch_backoff.py``): 是则返回最早放行的时刻.

    有任何一个现在就能取、还有没下过的地址或资源兜底一时失败, 都返回 ``None``. 预告片不走图片的再试间隔."""
    if store is None or gap.item is CompletenessItem.TRAILER:
        return None
    if any(u.state == "untried" for u in gap.urls) or any(status == "transient" for _n, status in gap.resources):
        return None
    moments: list[datetime] = []
    for url in {u.url for u in gap.urls if u.state == "transient"}:
        try:
            history = await store.resource_fetch_history(url)
        except Exception:
            logger.warning("resource fetch history not read", url=url, exc_info=True)
            return None
        wait = pending_backoff(history, now=now)
        if wait is None:
            return None
        moments.append(wait.until)
    return min(moments, default=None)


def failed_targets(gap: ItemGap, rescue: Collection[str]) -> tuple[set[str], bool]:
    """暂时失败的项要再问哪些站、要不要重下. 有兜底失败记录的站归 ``rescue_backoff`` 补抓, 这里不重复排."""
    candidates = {k for k, _v in gap.considered}
    keys = {s.site for s in gap.sites if s.outcome in SITE_FAILED - {"url_failed"}}
    redownload = (
        any(u.state == "transient" for u in gap.urls)
        or any(s.outcome == "url_failed" for s in gap.sites)
        or any(status == "transient" for _n, status in gap.resources)
    )
    return (keys & candidates) - set(rescue), redownload


@dataclass
class FilmScan:
    metadata_id: int
    number: str
    content_type: str
    variant: str
    release: str | None
    gaps: dict[CompletenessItem, ItemGap]
    rows: dict[str, SourceGap]
    """盘点之后的记录 (项 → 行)."""
    rescue: frozenset[str] = frozenset()
    """有未解决兜底失败记录的站."""
    held: dict[str, datetime] = field(default_factory=dict)
    """项 → 要重下的地址最早放行的时刻 (只在排再试时填)."""


@dataclass
class ScanSummary:
    films: dict[int, FilmScan] = field(default_factory=dict)
    answers: Answers = field(default_factory=dict)
    counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    """(项, 状态) → 部数, 只计这次判定过的片."""


_LAST_SCAN: WeakKeyDictionary[Repository, tuple[datetime, dict[str, int]]] = WeakKeyDictionary()
"""最近一次全库盘点: (时间, 等着再试的部数按起因)."""


def last_scan(repo: Repository) -> tuple[datetime | None, dict[str, int]]:
    found = _LAST_SCAN.get(repo)
    return found if found is not None else (None, {})


def _resolved_by(meta: Metadata, item: CompletenessItem) -> str | None:
    return next(
        (
            key
            for key, snap in current_sources(meta.raw or {}).items()
            if isinstance(snap, dict)
            and item in snapshot_items(snap)
            # 旧 NFO 兜底的简介是网上给了值才算找到
            and not (item is CompletenessItem.PLOT and key.startswith(str(SiteName.LOCAL_NFO)))
        ),
        None,
    )


def _merged_considered(old: list[list[str]], gap: ItemGap) -> list[list[str]]:
    """已经处理过的候选: 去掉移出路由的; 新出现 / 版本变了的, 站已经答复过的直接收下, 没问过的和资源兜底留给再试."""
    before = dict(old)
    answered = {s.site for s in gap.sites if s.outcome != "not_asked"}
    out: list[list[str]] = []
    for key, version in gap.considered:
        if before.get(key) == version or (not key.startswith(RESOURCE_PREFIX) and key in answered):
            out.append([key, version])
        elif key in before:
            out.append([key, before[key]])
    return out


def _processed(gap: ItemGap) -> list[list[str]]:
    """新记录里算处理过的候选. 旧 NFO 兜底的项补问不会问, 没问过的站留成新来源, 下一轮就排 (不等按时间再试)."""
    if not gap.nfo_fallback:
        return gap.considered
    unasked = set(gap.unasked)
    return [pair for pair in gap.considered if pair[0] not in unasked]


def _merge_row(
    old: SourceGap | None, metadata_id: int, gap: ItemGap, meta: Metadata, now: datetime
) -> SourceGap | None:
    """这一项盘点之后该是什么行; ``None`` = 不动 (没有行也不建)."""
    if gap.state in _OPEN:
        if old is None or old.state == FOUND:
            return SourceGap(
                metadata_id=metadata_id,
                item=str(gap.item),
                state=gap.state,
                kind=gap.kind,
                considered=_processed(gap),
                classified_at=now,
            )
        row = SourceGap(**old.model_dump())
        row.state, row.kind, row.considered = gap.state, gap.kind, _merged_considered(old.considered, gap)
        row.failed_retries = 0
        return row
    if old is None or old.state == FOUND:
        if gap.state != FAILED:
            return None
        return SourceGap(
            metadata_id=metadata_id,
            item=str(gap.item),
            state=WAITING,
            kind=gap.kind,
            considered=_processed(gap),
            classified_at=now,
        )
    row = SourceGap(**old.model_dump())
    if gap.state in (FAILED, PENDING, UNADOPTED):
        row.state = WAITING
    elif gap.state == PRESENT:
        row.state, row.resolved_at, row.resolved_by = FOUND, now, _resolved_by(meta, gap.item)
    return row


def _mgs_archive_wanted(hot: HotSettings, meta: Metadata, seconds: float | None) -> bool:
    """这部片现在请不请 ``wayback_mgstage``: 与引擎第三段同一个判定 (``runtime_unmatched``), 文件片长取条目绑定的文件、
    各来源片长取库里现行快照."""
    if meta.id is None or not is_mgs_number(meta.number):
        return False
    if not seconds:
        return False
    info = hot.video_info
    runtimes = {
        base_site(key): snap.get("runtime")
        for key, snap in current_sources(meta.raw or {}).items()
        if base_site(key) != str(SiteName.LOCAL_NFO) and isinstance(snap, dict)
    }
    duration = FileDuration(seconds, info.duration_tolerance_percent, info.duration_tolerance_minutes)
    return runtime_unmatched(meta.number, duration, runtimes, MGS_RUNTIME_SITES)


async def load_facts(
    repo: Repository, hot: HotSettings, store: SourcesStore | None, metas: Sequence[Metadata], answers: Answers
) -> list[FilmFacts]:
    """一批影片判定要的记录."""
    downloaded = downloaded_items(hot.scraping.download_resources)
    items = managed_items(hot.completeness.required)
    keys = {key for m in metas for key in resource_keys(m, downloaded)}
    usable = await repo.usable_resource_keys(keys) if keys else set()
    urls: set[str] = set()
    for meta in metas:
        states = evaluate(meta, downloaded=downloaded, usable=usable)
        urls |= wanted_urls(meta, [i for i in items if states[i] is not CompletenessState.PRESENT])
    fetches = await gap_reads.current_fetches(store, urls)
    placeholders = await repo.placeholder_resource_keys(urls)
    usable |= await repo.usable_resource_keys(urls - keys) if urls - keys else set()
    ids = [m.id for m in metas if m.id is not None]
    checks = await repo.online_checks(ids)
    rescue: dict[int, dict[str, Any]] = {}
    for row in await repo.unresolved_rescue_failures(metadata_ids=ids):
        rescue.setdefault(row.metadata_id, {})[row.site] = row
    files = await load_file_facts_many(repo, [m.id for m in metas if m.id is not None and is_mgs_number(m.number)])
    return [
        FilmFacts(
            meta,
            answers=answers.get(meta.number.upper(), {}),
            fetches=fetches,
            usable=usable,
            placeholders=placeholders,
            check=checks.get(meta.id),
            rescue=rescue.get(meta.id, {}),
            mgs_archive=_mgs_archive_wanted(hot, meta, files[meta.id].seconds if meta.id in files else None),
        )
        for meta in metas
        if meta.id is not None
    ]


async def scan_source_gaps(
    repo: Repository,
    hot: HotSettings,
    *,
    store: SourcesStore | None,
    now: datetime | None = None,
    ids: Collection[int] | None = None,
    dry_run: bool = False,
) -> ScanSummary:
    """重判缺项的片并写回 ``source_gaps``. ``ids`` 只判这些; ``dry_run`` 不写库."""
    stamp = now or datetime.now(UTC)
    items = managed_items(hot.completeness.required)
    downloaded = downloaded_items(hot.scraping.download_resources)
    existing_rows = await repo.source_gaps(ids)
    if ids is None:
        missing = await repo.list_metadata_ids(missing_items=items, missing_downloaded=downloaded, discarded=False)
        if CompletenessItem.PLOT in items:  # 旧 NFO 兜底的简介完整度算「有」, 这里另外带上
            missing = [*missing, *await repo.nfo_plot_metadata_ids()]
        targets = sorted(set(missing) | {r.metadata_id for r in existing_rows})
        answers = await load_movie_answers(store)
    else:
        targets = sorted(set(ids))
        answers = {}
    existing: dict[int, dict[str, SourceGap]] = {}
    for row in existing_rows:
        existing.setdefault(row.metadata_id, {})[row.item] = row
    summary = ScanSummary(answers=answers)
    backfill = backfill_run.active(hot)
    for chunk in batched(targets, 500, strict=False):
        metas = [m for m in await repo.get_metadata_by_ids(list(chunk)) if m.discarded_at is None]
        if ids is not None:
            answers.update(await load_movie_answers(store, [m.number for m in metas]))
        changed: list[SourceGap] = []
        dropped: list[tuple[int, str]] = []
        for facts in await load_facts(repo, hot, store, metas, answers):
            meta = facts.meta
            assert meta.id is not None
            gaps = classify(facts, hot, downloaded=downloaded, backfill=backfill, now=stamp)
            await asyncio.sleep(0)  # 归类是纯 CPU (一部几毫秒): 逐部让出事件循环, 全库盘点时接口照常应答
            old_rows = existing.get(meta.id, {})
            rows: dict[str, SourceGap] = {}
            for item, gap in gaps.items():
                old = old_rows.get(str(item))
                if gap.state in _OPEN:
                    summary.counts[str(item), gap.state] += 1
                row = _merge_row(old, meta.id, gap, meta, stamp)
                if row is None:
                    if old is not None:
                        rows[old.item] = old
                    continue
                if row.state == FOUND and row.resolved_at and stamp - _aware(row.resolved_at) > FOUND_KEEP:
                    dropped.append((meta.id, row.item))
                    continue
                rows[row.item] = row
                if old is None or row.model_dump() != old.model_dump():
                    changed.append(row)
            managed = {str(i) for i in gaps}
            dropped += [(meta.id, name) for name in old_rows if name not in managed]
            summary.films[meta.id] = FilmScan(
                meta.id,
                meta.number,
                str(meta.content_type),
                meta.variant or "",
                meta.release,
                gaps,
                rows,
                frozenset(facts.rescue),
            )
        if not dry_run:
            await repo.save_source_gaps(changed)
            await repo.delete_source_gaps(dropped)
    if ids is None and not dry_run:
        _LAST_SCAN[repo] = (stamp, _waiting_counts(summary))
    return summary


async def note_source_gaps(repo: Repository, hot: HotSettings, meta: Metadata) -> None:
    """一次刮削写库之后重判这部片 (别的任务刮到了新值时直接记「找到了」, 不多发请求). 出错只记日志, 不挡刮削."""
    if meta.id is None:
        return
    try:
        with failures.watch("source_gap_record", "「暂时找不到」没记下"):
            await scan_source_gaps(repo, hot, store=sources_runtime.get_store(), ids=[meta.id])
    except Exception:
        logger.warning("source gap record failed", metadata_id=meta.id, exc_info=True)


@dataclass
class RetryPlan:
    """一部片这一轮要再试什么."""

    cause: str
    sites: set[str] = field(default_factory=set)
    rows: dict[str, set[str]] = field(default_factory=dict)
    """项 → 这一项要问的候选键 (站名或 ``res:``); 空集 = 只重下图片."""
    images_only: bool = True
    redownload: bool = False
    failed_rows: set[str] = field(default_factory=set)
    """这次因暂时失败到了退避时间而排上的项."""


def _new_targets(row: SourceGap, gap: ItemGap) -> dict[str, str]:
    """来源有变化、还没处理的候选: 键 → 起因."""
    before = dict(row.considered)
    out: dict[str, str] = {}
    unasked = set(gap.unasked)
    for key, version in gap.considered:
        if before.get(key) == version:
            continue
        if not key.startswith(RESOURCE_PREFIX) and key not in unasked:
            continue
        out[key] = CAUSE_RULE_CHANGE if key in before else CAUSE_NEW_SOURCE
    return out


_CAUSE_ORDER = {CAUSE_MANUAL: 0, CAUSE_NEW_SOURCE: 1, CAUSE_RULE_CHANGE: 2, CAUSE_TIMER: 3}


def _plan_retry(film: FilmScan, now: datetime, asked_elsewhere: Collection[str]) -> RetryPlan | None:
    """``asked_elsewhere`` 是缺项补问会问的项 (``online_checks`` 未核完): 那些项的新来源不重复排."""
    images = {
        str(i)
        for i in (
            CompletenessItem.THUMB,
            CompletenessItem.POSTER,
            CompletenessItem.EXTRAFANART,
            CompletenessItem.TRAILER,
        )
    }
    plan: RetryPlan | None = None
    for name, row in film.rows.items():
        gap = film.gaps.get(CompletenessItem(name))
        if gap is None or row.state not in _LIVE:
            continue
        keys: set[str] = set()
        redownload = failed = False
        cause: str | None = None
        candidates = {k for k, _v in gap.considered if not k.startswith(RESOURCE_PREFIX)}
        if row.last_retry_cause == CAUSE_MANUAL_REQUESTED:
            cause, keys = CAUSE_MANUAL, {k for k, _v in gap.considered}
            redownload = row.kind == DEAD_URLS
        else:
            new = _new_targets(row, gap)
            if new and name not in asked_elsewhere:
                cause = CAUSE_NEW_SOURCE if CAUSE_NEW_SOURCE in new.values() else CAUSE_RULE_CHANGE
                keys = set(new)
            elif (due := timer_due_at(row, film.release, now)) is not None and now >= due:
                cause = CAUSE_TIMER
                if row.kind == DEAD_URLS:
                    redownload = True
                elif candidates:
                    keys = candidates
            elif (due := failed_due_at(row, gap, film.rescue, film.held.get(name))) is not None and now >= due:
                cause, failed = CAUSE_TIMER, True
                keys, redownload = failed_targets(gap, film.rescue)
        if cause is None or (not keys and not redownload):
            continue
        if plan is None:
            plan = RetryPlan(cause)
        elif _CAUSE_ORDER[cause] < _CAUSE_ORDER[plan.cause]:
            plan.cause = cause
        plan.rows[name] = keys
        if failed:
            plan.failed_rows.add(name)
        plan.sites |= {k for k in keys if not k.startswith(RESOURCE_PREFIX)}
        plan.redownload |= redownload or any(k.startswith(RESOURCE_PREFIX) for k in keys)
        plan.images_only &= name in images
    return plan


def _waiting_counts(summary: ScanSummary) -> dict[str, int]:
    """等着因来源变化 / 手动要求再试的部数, 按起因."""
    out: Counter[str] = Counter()
    for film in summary.films.values():
        causes: set[str] = set()
        for name, row in film.rows.items():
            gap = film.gaps.get(CompletenessItem(name))
            if gap is None or row.state not in _LIVE:
                continue
            if row.last_retry_cause == CAUSE_MANUAL_REQUESTED:
                causes.add(CAUSE_MANUAL_REQUESTED)
            else:
                causes.update(_new_targets(row, gap).values())
        out.update(causes)
    return dict(out)


async def queue_source_gap_retries(
    repo: Repository,
    hot: HotSettings,
    *,
    now: datetime | None = None,
    sessions: SessionStore | None = None,
    store: SourcesStore | None = None,
    limit: int = BATCH,
    image_limit: int = IMAGE_BATCH,
) -> int:
    """增量盘点, 再为该再试的片排低优先级任务; 返回排了几部."""
    stamp = now or datetime.now(UTC)
    store = store or sources_runtime.get_store()
    summary = await scan_source_gaps(repo, hot, store=store, now=stamp)
    if not (hot.scraping.rescue_auto_retry or backfill_run.active(hot)):
        return 0
    checks = await repo.online_checks()
    plans: list[tuple[FilmScan, RetryPlan]] = []
    handled: list[SourceGap] = []
    for film in summary.films.values():
        check = checks.get(film.metadata_id)
        asked = set(check.items) if check is not None and check.checked_at is None else set[str]()
        # 补问会问的新来源记成处理过, 免得以后重复问
        for name in asked & set(film.rows):
            row = film.rows[name]
            gap = film.gaps.get(CompletenessItem(name))
            if gap is not None and row.state in _LIVE and _new_targets(row, gap):
                row.considered = gap.considered
                handled.append(row)
        for name, row in film.rows.items():
            gap = film.gaps.get(CompletenessItem(name))
            if gap is None or row.state != WAITING or gap.state != FAILED:
                continue
            if (held := await address_held_until(store, gap, stamp)) is not None:
                film.held[name] = held
        if (plan := _plan_retry(film, stamp, asked)) is not None:
            plans.append((film, plan))
    await repo.save_source_gaps(handled)
    if not plans:
        return 0
    running = await repo.find_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.SCRAPE])
    normal_queued = any(t.status is TaskStatus.QUEUED and t.priority > PRIORITY for t in running)
    mine = [t for t in running if t.priority == PRIORITY]
    inflight = Counter(str(site) for t in mine for site in (t.payload or {}).get("only_sites", ()))
    busy = {str((t.payload or {}).get("number")).upper() for t in running}
    files = await repo.list_media_files(metadata_ids=[f.metadata_id for f, _p in plans], limit=None)
    with_file = {f.metadata_id for f in files}
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    allowance = SiteAllowance(hot, sessions, inflight=inflight, blocked=faulty | _challenged(summary.answers, stamp))
    room = 0 if normal_queued else max(limit - len(mine), 0)  # 有正常任务排队时让位
    payloads: list[ScrapePayload] = []
    changed: list[SourceGap] = []
    redownloads = 0
    for film, plan in sorted(plans, key=lambda p: (_CAUSE_ORDER[p[1].cause], p[0].metadata_id)):
        if len(payloads) >= room:
            break
        if film.metadata_id not in with_file or film.number.upper() in busy:
            continue
        if not plan.sites and plan.redownload and redownloads >= image_limit:
            continue
        sites = [site for site in sorted(plan.sites) if allowance.take(site)]
        # 要问的站这一轮一个名额都没有 (暂停 / 预算), 又没有哪一项能记成「这一档做过了」: 不排,
        # 免得站点暂停期间每个整点都排一个只下图片的任务.
        if (
            plan.sites
            and not sites
            and not any(not keys or any(k.startswith(RESOURCE_PREFIX) for k in keys) for keys in plan.rows.values())
        ):
            continue
        only_download = plan.redownload and not sites
        if only_download and redownloads >= image_limit:
            continue
        parts = {ScrapePart.images} if plan.images_only else set[ScrapePart]()
        if not parts and not sites:
            continue
        redownloads += only_download
        manual = plan.cause == CAUSE_MANUAL
        payloads.append(
            ScrapePayload(
                number=film.number,
                content_type=ContentType(film.content_type),
                variant=film.variant,
                only_sites=sites,
                fresh_sites=sites,
                parts=parts,
                no_organize=True,
                recheck_misses=manual,
                refetch_images=manual,
                backfill=backfill_run.active(hot),
                daily_share=daily_shares(hot, sites),
            )
        )
        busy.add(film.number.upper())
        for name, keys in plan.rows.items():
            row = film.rows[name]
            gap = film.gaps[CompletenessItem(name)]
            done = {k for k in keys if k.startswith(RESOURCE_PREFIX) or k in sites}
            if keys and not done:
                continue  # 这一项要问的站这一轮都没名额: 留到下一轮
            current = dict(gap.considered)
            merged = dict(row.considered)
            merged.update({k: current[k] for k in done})
            row.considered = [[k, v] for k, v in merged.items()]
            row.last_retry_at, row.last_retry_cause = stamp, plan.cause
            if name in plan.failed_rows:
                row.failed_retries += 1
            elif plan.cause == CAUSE_TIMER:
                row.auto_retries += 1
            changed.append(row)
    await repo.save_source_gaps(changed)
    if payloads:
        with as_system_origin():
            await repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
        logger.info("source gap retries queued", count=len(payloads))
    return len(payloads)


async def retry_film(
    repo: Repository,
    hot: HotSettings,
    meta: Metadata,
    items: Collection[CompletenessItem] | None,
    *,
    store: SourcesStore | None,
    now: datetime | None = None,
) -> tuple[list[CompletenessItem], list[str]]:
    """手动再试一部片 (立即排一个任务): 候选站全部点名, 不沿用「查无」记忆、不等下载退避, 不整理. 返回 (排了哪些项, 点名了哪些站)."""
    assert meta.id is not None
    stamp = now or datetime.now(UTC)
    summary = await scan_source_gaps(repo, hot, store=store, ids=[meta.id], now=stamp)
    film = summary.films.get(meta.id)
    if film is None:
        return [], []
    chosen = [
        item
        for item, gap in film.gaps.items()
        if gap.state in (NOSOURCE, PARTIAL, FAILED, PENDING) and (items is None or item in items)
    ]
    if not chosen:
        return [], []
    sites = sorted({k for item in chosen for k, _v in film.gaps[item].considered if not k.startswith(RESOURCE_PREFIX)})
    image_items = {
        CompletenessItem.THUMB,
        CompletenessItem.POSTER,
        CompletenessItem.EXTRAFANART,
        CompletenessItem.TRAILER,
    }
    parts = {ScrapePart.images} if set(chosen) <= image_items else set[ScrapePart]()
    if not sites and not parts:
        return [], []
    payload = ScrapePayload(
        number=film.number,
        content_type=ContentType(film.content_type),
        variant=film.variant,
        only_sites=sites,
        fresh_sites=sites,
        parts=parts,
        no_organize=True,
        recheck_misses=True,
        refetch_images=True,
    )
    await repo.create_task(TaskType.SCRAPE, payload, priority=0)
    changed = []
    for item in chosen:
        if (row := film.rows.get(str(item))) is not None:
            row.considered = film.gaps[item].considered
            row.last_retry_at, row.last_retry_cause = stamp, CAUSE_MANUAL
            changed.append(row)
    await repo.save_source_gaps(changed)
    return chosen, sites


@dataclass
class RetryEstimate:
    films: int
    requests: dict[str, int]
    """站 → 估计请求数."""


async def retry_all(
    repo: Repository,
    hot: HotSettings,
    items: Collection[CompletenessItem] | None,
    *,
    store: SourcesStore | None,
    dry_run: bool,
    now: datetime | None = None,
) -> RetryEstimate:
    """「全部再试」: 记下要求, 由定时检查按现有限速分批排 (``dry_run`` 只估请求数)."""
    stamp = now or datetime.now(UTC)
    summary = await scan_source_gaps(repo, hot, store=store, now=stamp, dry_run=dry_run)
    files = await repo.list_media_files(metadata_ids=list(summary.films), limit=None)
    with_file = {f.metadata_id for f in files}
    films = 0
    requests: Counter[str] = Counter()
    changed: list[SourceGap] = []
    for film in summary.films.values():
        rows = [
            row
            for name, row in film.rows.items()
            if row.state in _LIVE and (items is None or CompletenessItem(name) in items)
        ]
        if not rows or film.metadata_id not in with_file:
            continue
        films += 1
        sites = {
            k
            for row in rows
            for k, _v in film.gaps[CompletenessItem(row.item)].considered
            if not k.startswith(RESOURCE_PREFIX)
        }
        for site in sites:
            requests[site] += SITE_REQUESTS_PER_FILM.get(site, REQUESTS_PER_FILM)
        for row in rows:
            row.last_retry_cause = CAUSE_MANUAL_REQUESTED
            changed.append(row)
    if not dry_run:
        await repo.save_source_gaps(changed)
        _LAST_SCAN[repo] = (stamp, {**last_scan(repo)[1], CAUSE_MANUAL_REQUESTED: films})
    return RetryEstimate(films, dict(sorted(requests.items())))


async def request_scan(repo: Repository) -> int | None:
    """排一个盘点任务 (已经有排着 / 在跑的就用它); 返回任务 id."""
    running = await repo.find_tasks(
        statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.SOURCE_GAP_SCAN]
    )
    if running:
        return running[0].id
    task = await repo.create_task(TaskType.SOURCE_GAP_SCAN, SourceGapScanPayload(version=code_version()), priority=-1)
    return task.id


async def ensure_scan_for_version(repo: Repository) -> None:
    """装上新版本后盘点一次 (任务记录被清掉了会再跑一次, 盘点离线且幂等)."""
    version = code_version()
    done = await repo.find_tasks(task_types=[TaskType.SOURCE_GAP_SCAN])
    if any((t.payload or {}).get("version") == version for t in done):
        return
    with as_system_origin():
        await repo.create_task(TaskType.SOURCE_GAP_SCAN, SourceGapScanPayload(version=version), priority=-1)


class SourceGapScanHandler(TaskHandler[SourceGapScanPayload, SourceGapScanResult]):
    def __init__(self, repo: Repository, hot: HotSettings, hot_source: Any = None) -> None:
        super().__init__(payload_t=SourceGapScanPayload, result_t=SourceGapScanResult)
        self._repo = repo
        self._hot = hot
        self._hot_source = hot_source

    async def handle(self, payload: SourceGapScanPayload) -> TaskResult[SourceGapScanResult]:
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        await self.report_progress(0, 0, "source gaps")
        summary = await scan_source_gaps(self._repo, hot, store=sources_runtime.get_store())
        nosource: Counter[str] = Counter()
        partial: Counter[str] = Counter()
        for (item, state), count in summary.counts.items():
            (nosource if state == NOSOURCE else partial)[item] += count
        return TaskResult(
            True,
            result=SourceGapScanResult(films=len(summary.films), nosource=dict(nosource), partial=dict(partial)),
        )
