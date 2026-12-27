"""(fork) 一部片「暂时找不到」的逐站记录 (详情页展开时现算, 不另存; 见 ``handlers/source_gaps.py``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.reconcile import base_site
from ..enums import CompletenessItem
from ..media.fetch_backoff import pending_backoff
from ..parsing import ContentType
from ..sources import gap_reads
from ..sources.answered import load_movie_answers
from .rescue_backoff import next_auto_retry_at
from .retry_steps import BACKOFF
from .source_gap_classify import (
    FAILED,
    NOSOURCE,
    PARTIAL,
    ItemGap,
    UrlResult,
    role_of,
)
from .source_gaps import (
    MAX_TIMER_RETRIES,
    _failed_targets,
    address_held_until,
    failed_due_at,
    load_facts,
    scan_source_gaps,
    timer_due_at,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..config.manager import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..db.rescue_failure_models import RescueFailure
    from ..sources.store import SourcesStore

logger = structlog.get_logger(__name__)

SHOWN_STATES = (NOSOURCE, PARTIAL, FAILED)


@dataclass
class SiteRecord:
    site: str
    role: str
    outcome: str
    at: datetime | None = None
    first_at: datetime | None = None
    count: int = 0
    """同样的结果出现过几次."""
    how: str | None = None
    """``direct`` / ``browser`` / ``mirror`` 本机镜像 / ``reuse`` 复用留存页 / ``file`` / ``archive`` 网页存档."""
    exit: str | None = None
    """出口名; 直连请求而为空 = 当时没记."""
    http_status: int | None = None
    reason: str | None = None
    task_id: int | None = None


@dataclass
class UrlRecord:
    url: str
    site: str | None
    method: str | None
    outcome: str
    state: str
    http_status: int | None = None
    at: datetime | None = None
    count: int = 0
    next_at: datetime | None = None
    exit: str | None = None
    same_exit_ok: bool = False
    """同一出口、同一主机前后一小时内别的地址下载成功 (排除出口问题)."""
    final_url: str | None = None
    history_missing: bool = False
    """历次下载记录这次没取到: ``count`` / ``next_at`` 不可信, 不是「0 次」."""


@dataclass
class ItemRecord:
    item: CompletenessItem
    state: str
    kind: str | None
    classified_at: datetime | None = None
    auto_retries: int = 0
    max_auto_retries: int = MAX_TIMER_RETRIES
    last_retry_at: datetime | None = None
    last_retry_cause: str | None = None
    next_retry_at: datetime | None = None
    sites: list[SiteRecord] = field(default_factory=list)
    urls: list[UrlRecord] = field(default_factory=list)
    resources: list[tuple[str, str]] = field(default_factory=list)
    unasked: list[str] = field(default_factory=list)


def _aware(value: str | datetime) -> datetime:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _how(site: str, row: Mapping[str, Any]) -> str:
    if site.startswith("wayback"):
        return "archive"
    if row.get("rendered"):
        return "browser"
    if row.get("method") == "DB" or row.get("origin_kind") == "db":
        return "mirror"
    if row.get("origin_kind") in ("reuse", "file"):
        return str(row["origin_kind"])
    return "direct"


def _site_record(
    hot: HotSettings,
    content_type: ContentType,
    site: str,
    outcome: str,
    rows: Sequence[Mapping[str, Any]],
    at: datetime | None,
    reason: str | None,
) -> SiteRecord:
    record = SiteRecord(site, role_of(hot, content_type, site), outcome, at=at, reason=reason)
    if not rows:
        return record
    latest = rows[-1]
    same = [
        r
        for r in rows
        if (r["kind"], r.get("outcome"), r.get("reason"))
        == (latest["kind"], latest.get("outcome"), latest.get("reason"))
    ]
    record.at, record.first_at, record.count = _aware(latest["at"]), _aware(same[0]["at"]), len(same)
    record.how, record.exit = _how(site, latest), latest.get("exit")
    record.http_status, record.task_id = latest.get("http_status"), latest.get("task_id")
    record.reason = reason or latest.get("reason")
    return record


async def _url_record(
    store: SourcesStore | None, result: UrlResult, fetches: Mapping[str, list[dict[str, Any]]]
) -> UrlRecord:
    rows = sorted(fetches.get(result.url, ()), key=lambda r: r["fetched_at"])
    latest = next((r for r in reversed(rows) if r["method"] == result.method), rows[-1] if rows else None)
    record = UrlRecord(
        result.url, result.site, result.method, result.label, result.state, result.http_status, result.at
    )
    if latest is None or store is None:
        return record
    record.site = record.site or latest.get("site_key")
    record.exit = latest["detail"].get("exit")
    record.final_url = latest["detail"].get("final_url")
    try:
        history = await store.resource_fetch_history(result.url)
    except Exception:
        logger.warning("resource fetch history not read", url=result.url, exc_info=True)
        history = []
        record.history_missing = True
    record.count = len(history)
    if (backoff := pending_backoff(history)) is not None:
        record.next_at = backoff.until
    if record.exit and record.at is not None and result.state == "dead" and result.label == "gone":
        record.same_exit_ok = await gap_reads.same_exit_succeeded(store, result.url, record.exit, record.at)
    return record


async def film_records(
    repo: Repository,
    hot: HotSettings,
    meta: Metadata,
    *,
    store: SourcesStore | None,
    auto_retry_rescue: bool,
    now: datetime | None = None,
) -> list[ItemRecord]:
    """这部片「暂时找不到 / 暂时失败」的各项记录; 只读."""
    assert meta.id is not None
    stamp = now or datetime.now(UTC)
    summary = await scan_source_gaps(repo, hot, store=store, ids=[meta.id], now=stamp, dry_run=True)
    film = summary.films.get(meta.id)
    if film is None:
        return []
    answers = await load_movie_answers(store, [meta.number])
    facts = (await load_facts(repo, hot, store, [meta], answers))[0]
    requests = await gap_reads.film_requests(store, meta.number)
    by_site: dict[str, list[dict[str, Any]]] = {}
    for key, rows in requests.items():
        by_site.setdefault(base_site(key), []).extend(rows)
    for rows in by_site.values():
        rows.sort(key=lambda r: r["at"])
    content_type = ContentType(meta.content_type)
    rescue: dict[str, RescueFailure] = dict(facts.rescue)
    stored_rows = {row.item: row for row in await repo.source_gaps([meta.id])}
    out: list[ItemRecord] = []
    for item, gap in film.gaps.items():
        if gap.state not in SHOWN_STATES:
            continue
        out.append(
            await _item_record(
                hot,
                content_type,
                store,
                item,
                gap,
                facts.fetches,
                by_site,
                rescue,
                stored_rows.get(str(item)),
                meta,
                stamp,
                auto_retry_rescue,
            )
        )
    return out


async def _item_record(
    hot: HotSettings,
    content_type: ContentType,
    store: SourcesStore | None,
    item: CompletenessItem,
    gap: ItemGap,
    fetches: Mapping[str, list[dict[str, Any]]],
    by_site: Mapping[str, list[dict[str, Any]]],
    rescue: Mapping[str, RescueFailure],
    row: Any,
    meta: Metadata,
    now: datetime,
    auto_retry_rescue: bool,
) -> ItemRecord:
    record = ItemRecord(item, gap.state, gap.kind, resources=list(gap.resources), unasked=gap.unasked)
    record.sites = [
        _site_record(hot, content_type, s.site, s.outcome, by_site.get(s.site, ()), s.at, s.reason) for s in gap.sites
    ]
    # 记录里有请求、但这一项不问的站也列出来 (附原因由界面按角色写)
    listed = {s.site for s in gap.sites}
    record.sites += [
        _site_record(hot, content_type, site, "not_candidate", rows, None, None)
        for site, rows in sorted(by_site.items())
        if site not in listed and site != "local_nfo"
    ]
    record.urls = [await _url_record(store, r, fetches) for r in gap.urls]
    # 暂时失败的项什么时候再试由下面的到期时间定; 单个地址的放行时刻不等于会有人去取
    next_times = [
        u.next_at for u in record.urls if u.next_at is not None and u.state == "transient" and gap.state != FAILED
    ]
    for site in gap.sites:
        if (failure := rescue.get(site.site)) is not None:
            at = next_auto_retry_at(failure, auto_retry=auto_retry_rescue, retry_max=hot.scraping.rescue_retry_max)
            if at is not None:
                next_times.append(at)
    if row is not None:
        record.classified_at, record.auto_retries = _aware(row.classified_at), row.auto_retries
        record.last_retry_at = _aware(row.last_retry_at) if row.last_retry_at else None
        record.last_retry_cause = row.last_retry_cause
        due = timer_due_at(row, meta.release, now)
        if gap.state == FAILED:
            keys, redownload = _failed_targets(gap, rescue)
            # 这里没有要再问 / 重下的 (只剩兜底补抓的站): 上限记 0, 界面不显示「已再试 0 / 3 次」
            record.auto_retries = row.failed_retries
            record.max_auto_retries = len(BACKOFF) if keys or redownload else 0
            due = failed_due_at(row, gap, rescue, await address_held_until(store, gap, now))
        if due is not None:
            next_times.append(due)
    record.next_retry_at = min(next_times, default=None)
    return record
