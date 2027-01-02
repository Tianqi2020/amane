"""(fork) 封面兜底: 图片物化后封面一张都没下到时的「只补封面」回合 (接在剧照回合之后, 见 ``handlers/scrape_cover``).

下架片的封面地址聚合后「不为空」(各站给的都是已失效的 DMM 图, 或只剩带水印的图), 按字段为空触发的第三段不会为封面请求兜底站.
物化完 ``MaterializedImages.cover_missing`` 为真时, 刮削处理器调这里的 ``rescue_cover`` 再找一轮封面. 规则与剧照回合 (``stills_rescue``) 同口径:

* **来源**: 用户这一类型 ``rescue_routes`` 里 ``rescue_fields`` 允许补封面的兜底站按路由顺序 (调用方已减去字段黑名单与锁定字段),
  再接上允许补封面的按需站 (``cover_sources``).
* **请求**: 这次刮削第三段已请求过的站不再请求: 通过了身份核对的直接用它的快照, 被丢弃 / 没查到 / 出错的不再试;
  其余经 ``stills_rescue._fetch`` (即 ``engine._fetch_one``, 限速、主机门、熔断、缓存快照复用都与第三段相同).
  限定范围的刮削里不许请求的站 (``stored_only``) 只读库里的快照 (``stills_rescue.stored_rescue_data``), 以前补到的封面照常能再用.
* **身份核对**: ``rescue.judge_rescue``, 参照沿用聚合结束时存下的 ``AggregateResult.stills_context``; 没有可比参照整回合跳过.
* **只补不覆盖**: 已试过的地址不再用; 一个站的新地址排在封面候选最前交 ``retry`` 重新物化, 下到就胜出, 后面的站不再请求.
* **(fork) 只有大竖图**: ``retry`` 返回 ``PORTRAIT_ONLY`` (没有横版封套, 但下到了可作封面的大竖图) 时接着找后面的站;
  全都没有横版封套就采用第一个给出大竖图的站 (封套仍空, 以后的刮削照常再找).
* **留痕**: 请求过且取回了数据的快照进 ``raw`` 带 ``_rescue``; 各站报告的触发原因记 ``COVER_GONE_TRIGGER``; 胜出的站记 ``accepted``
  (``fields = ["thumb_urls"]``) 并进 ``rescue_accepted``, 新地址在 ``item_sources`` 里记出自该站. 封面不是「补上的空字段」, 不记 ``rescue_fields``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog

from ..crawlers.models import MediaMetadata, SearchQuery
from ..enums import MetadataField
from .engine import CrawlerLike, FetchNode, RoutedCrawler, _comparable, _mark_details
from .models import AggregateResult, FetchAttempt, SiteObservation
from .rescue import RESCUE_MARK, RescueSiteReport, RescueStatus, judge_rescue
from .stale import IDENTITY_MARK, identity_mark
from .stills_rescue import (
    StillsContext,
    _fetch,
    _from_snapshot,
    _merge_reports,
    _report,
    keep_stored_snapshot,
    stored_rescue_data,
)

logger = structlog.get_logger()

COVER_GONE_TRIGGER = "thumb_gone"
"""``rescue_report[].triggers`` 里本回合的触发原因: 封面候选一张也没下到."""
_THUMB = str(MetadataField.THUMB_URLS)

PORTRAIT_ONLY = "portrait_only"
"""(fork) ``retry`` 的返回值: 没下到横版封套, 但下到了可作封面的大竖图."""

type Retry = Callable[[str, list[str]], Awaitable[bool | str]]
"""``retry(站键, 新地址)``: 新地址排在封面候选最前重新物化, 下到封面返回真; 只下到大竖图返回 ``PORTRAIT_ONLY``."""


def cover_sources(
    rescue_sites: Sequence[str],
    rescue_fields: Mapping[str, Collection[MetadataField]],
    *,
    rescue_ids: Collection[str],
    on_demand: Collection[str] = (),
) -> list[str]:
    """本回合可以请求的站: 允许补封面的真兜底站按 ``rescue_sites`` 的顺序在前, 允许补封面的按需站在后; 主路由的站不在本回合."""
    picked: list[str] = []
    late: list[str] = []
    for site in dict.fromkeys(str(s) for s in rescue_sites):
        if MetadataField.THUMB_URLS not in rescue_fields.get(site, ()):
            continue
        if site in on_demand:
            late.append(site)
        elif site in rescue_ids:
            picked.append(site)
    return [*picked, *late]


@dataclass
class CoverRound:
    """本回合的结果: 胜出的站键、各站报告、要写进第一层的观测与尝试."""

    winner: str | None = None
    reports: list[RescueSiteReport] = field(default_factory=list)
    observations: list[SiteObservation] = field(default_factory=list)
    attempts: list[FetchAttempt] = field(default_factory=list)


@dataclass(frozen=True)
class _Found:
    """(fork) 下到了图的一个站."""

    site: str
    key: str
    urls: list[str]
    data: MediaMetadata
    prior: Mapping[str, object] | None
    """这次刮削里它之前的兜底报告."""


def _adopt(result: AggregateResult, found: _Found, out: CoverRound, snapshots: Mapping[str, dict] | None) -> None:
    """采用这个站的新地址: 记进封面候选与来源、兜底报告."""
    key, urls, data = found.key, found.urls, found.data
    meta = result.metadata
    meta.thumb_urls = [*urls, *(u for u in meta.thumb_urls if u not in urls)]
    meta.item_sources[_THUMB] = {**meta.item_sources.get(_THUMB, {}), **dict.fromkeys(urls, key)}
    keep_stored_snapshot(result, key, snapshots)
    if data.source_url:
        meta.source_urls.setdefault(key, data.source_url)
    if key not in result.rescue_accepted:
        result.rescue_accepted.append(key)
    won = next((r for r in out.reports if r.key == key), None)
    if won is None:  # 沿用第三段的结果: 在它原来的报告上记
        won = _report(found.site, key, RescueStatus.ACCEPTED, None, trigger=COVER_GONE_TRIGGER)
        earlier_fields = found.prior.get("fields") if found.prior is not None else None
        won.fields = list(dict.fromkeys([*(earlier_fields if isinstance(earlier_fields, list) else []), _THUMB]))
        out.reports.append(won)
    else:
        won.status, won.fields = RescueStatus.ACCEPTED, [_THUMB]
    out.winner = key


async def rescue_cover(
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    result: AggregateResult,
    *,
    sites: Sequence[str],
    snapshots: Mapping[str, dict] | None = None,
    attempted: Collection[str] = (),
    retry: Retry,
    stored_only: Collection[str] = (),
) -> CoverRound:
    """找一轮封面 (见模块说明); 直接改 ``result`` (封面候选与来源、raw、兜底报告), 返回本回合的结果."""
    out = CoverRound()
    tried = set(attempted)
    ctx: StillsContext | None = result.stills_context
    if sites and (ctx is None or not _comparable(ctx.references)):
        for site in sites:
            out.reports.append(_report(site, site, RescueStatus.SKIPPED, "no_reference", triggered=False))
        _merge_reports(result, out.reports)
        logger.info("cover rescue skipped: no comparable reference", number=query.number, sites=list(sites))
        return out
    earlier = {str(r.get("key")): r for r in result.rescue_report if isinstance(r, Mapping)}
    portrait: _Found | None = None  # (fork) 第一个只给出大竖图的站
    for site in sites:
        node = FetchNode(site=site, lang=None)
        key = node.cache_key
        crawler = crawlers.get(site)
        if crawler is None:
            continue
        if isinstance(crawler, RoutedCrawler) and not crawler.accepts(query):
            if site not in stored_only:
                out.reports.append(_report(site, key, RescueStatus.SKIPPED, "number_routing", triggered=False))
            continue
        prior = earlier.get(key)
        prior_status = str(prior.get("status")) if prior is not None else None
        data: MediaMetadata | None
        if prior_status in (RescueStatus.ACCEPTED, RescueStatus.UNUSED) and isinstance(result.raw.get(key), Mapping):
            data = _from_snapshot(result.raw[key])  # 第三段刚取回且已过身份核对: 不重复请求
            if data is None:
                continue
        elif site in stored_only:
            assert ctx is not None  # 上面没有可比参照时已整体跳过
            data = stored_rescue_data(key, snapshots, ctx)
            if data is None:
                continue
        elif prior_status not in (None, RescueStatus.SKIPPED):
            continue  # 这次刮削里已被丢弃 / 没查到 / 出错 / 超时: 不再试
        else:
            report, data = await _fetch(node, query, crawlers, snapshots or {}, out, result, COVER_GONE_TRIGGER)
            if data is None:
                out.reports.append(report)
                continue
            assert ctx is not None  # 上面没有可比参照时已整体跳过
            verdict = judge_rescue(site, data, ctx.references, ctx.known_male(data))
            if not verdict.accepted:
                exclusion = verdict.to_exclusion()
                exclusion.cache_keys.append(key)
                result.excluded_sources.append(exclusion.to_dict())
                result.metadata.withdraw_refs(key)  # (fork, Q316) 聚合时照记过的链接一并撤掉
                result.identity_raw[key] = {
                    **data.model_dump(),
                    IDENTITY_MARK: identity_mark("excluded", datetime.now(UTC).isoformat(), _mark_details(exclusion)),
                }
                out.reports.append(
                    _report(site, key, RescueStatus.DISCARDED, str(verdict.reason), trigger=COVER_GONE_TRIGGER)
                )
                logger.warning(
                    "cover rescue result discarded", site=site, number=query.number, reason=str(verdict.reason)
                )
                continue
            result.raw[key] = {**data.model_dump(), RESCUE_MARK: True}
            report.status = RescueStatus.UNUSED
            out.reports.append(report)
        urls = [u for u in dict.fromkeys(data.thumb_urls) if u not in tried]
        if not urls:
            continue
        tried.update(urls)
        found = await retry(key, urls)
        if not found:
            continue
        candidate = _Found(site, key, urls, data, prior)
        if found == PORTRAIT_ONLY:  # (fork) 先记下, 后面的站可能有横版封套
            portrait = portrait or candidate
            continue
        _adopt(result, candidate, out, snapshots)
        logger.info("cover restored from rescue source", number=query.number, site=key)
        break
    if out.winner is None and portrait is not None:  # (fork)
        _adopt(result, portrait, out, snapshots)
        logger.info("portrait cover adopted from rescue source", number=query.number, site=portrait.key)
    _merge_reports(result, out.reports)
    return out
