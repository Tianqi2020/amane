"""(fork) 下架片剧照兜底: 刮削下载完图片后的「只补剧照」回合 (接在 ``handlers/scrape.py`` 的图片物化之后).

剧照一张都没下到、且试过的地址全部判「已下架 / 占位 / 不可用」(``ExtrafanartReport.all_gone``; 有网络错误、超时、5xx 的不触发) 时:
挑兜底来源 (``aggregate.stills_rescue.round_sources``, 用户的 ``rescue_routes`` 与字段黑名单 / 锁定字段说了算) → 请求并做身份核对 →
逐站重下 (``media.stills_round.acquire_probe_first``) → 改 ``AggregateResult`` (剧照接在最后、raw 带 ``_rescue``、兜底报告).
本回合真请求到的观测 / 尝试另写一次第一层 (``record_sources``). 剧照字段锁着时不跑. 任何异常只记日志, 不影响刮削.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..aggregate.models import ObservationCollector
from ..aggregate.stills_rescue import STILLS_GONE_TRIGGER, is_dmm_url, rescue_stills, round_sources, scene_sources
from ..enums import MetadataField
from ..media.pipeline import winner_site_first
from ..media.placeholders import size_policy_from_config
from ..media.stills_round import acquire_probe_first, drop_stamped
from ..sources.answered import known_misses_scope, misses_in  # (fork)
from ..sources.resource_context import ResourceSites, resource_context

if TYPE_CHECKING:
    from pathlib import Path

    from ..aggregate.engine import CrawlerLike
    from ..aggregate.models import AggregateResult
    from ..config.manager import HotSettings
    from ..crawlers.models import SearchQuery
    from ..media.resource_store import ResourceStore
    from ..media.stills_round import ExtrafanartReport
    from ..net.http import WebClient

logger = structlog.get_logger()


async def run_stills_round(
    *,
    report: ExtrafanartReport | None,
    locked: Collection[str],
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    result: AggregateResult,
    rescue_sites: Sequence[str],
    rescue_fields: Mapping[str, Collection[MetadataField]],
    rescue_ids: Collection[str],
    on_demand: Collection[str],
    start_hot: HotSettings,
    images_hot: HotSettings,
    snapshots: Mapping[str, dict] | None,
    store: ResourceStore,
    client: WebClient,
    metadata_id: int | None,
    task_id: int | None,
    record_sources: Callable[[ObservationCollector], Awaitable[dict[str, str]]],
    revalidate_remote: bool = True,
    stored_only: Collection[str] = (),
    known_missing: set[str] | None = None,
) -> dict[str, str]:
    """跑一次「只补剧照」回合 (不满足触发条件时什么都不做); 返回本回合写进第一层的 ``{站键: 快照哈希}``. 不抛异常.

    ``stored_only``: ``rescue_sites`` 里这次不许请求的站 (限定范围的刮削), 只读 ``snapshots`` 里它们的快照.
    ``known_missing``: 已答过「没有」、这次不再请求的站键; 本回合新答「没有」的会并进这个集合."""
    if report is None or not report.all_gone:
        return {}
    if str(MetadataField.EXTRAFANART) in locked:
        logger.info("stills rescue skipped: extrafanart locked", number=query.number)
        return {}
    try:
        return await _run(
            report=report,
            query=query,
            crawlers=crawlers,
            result=result,
            rescue_sites=rescue_sites,
            rescue_fields=rescue_fields,
            rescue_ids=rescue_ids,
            on_demand=on_demand,
            start_hot=start_hot,
            images_hot=images_hot,
            snapshots=snapshots,
            store=store,
            client=client,
            metadata_id=metadata_id,
            task_id=task_id,
            record_sources=record_sources,
            revalidate_remote=revalidate_remote,
            stored_only=stored_only,
            known_missing=known_missing,
        )
    except Exception as exc:
        task_issues.warn("补剧照回合", query.number, exc)
        logger.exception("stills rescue round failed", number=query.number)
        return {}


async def _run(
    *,
    report: ExtrafanartReport,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    result: AggregateResult,
    rescue_sites: Sequence[str],
    rescue_fields: Mapping[str, Collection[MetadataField]],
    rescue_ids: Collection[str],
    on_demand: Collection[str],
    start_hot: HotSettings,
    images_hot: HotSettings,
    snapshots: Mapping[str, dict] | None,
    store: ResourceStore,
    client: WebClient,
    metadata_id: int | None,
    task_id: int | None,
    record_sources: Callable[[ObservationCollector], Awaitable[dict[str, str]]],
    revalidate_remote: bool = True,
    stored_only: Collection[str] = (),
    known_missing: set[str] | None = None,
) -> dict[str, str]:
    attempted = report.attempted
    blacklist = start_hot.scraping.field_blacklist
    sites, skipped = round_sources(
        rescue_sites,
        rescue_fields,
        rescue_ids=rescue_ids,
        on_demand=on_demand,
        blacklist=blacklist,
        dmm_gone=any(is_dmm_url(u) for u in attempted),
    )
    skipped = {site: why for site, why in skipped.items() if site not in stored_only}  # 这次本来就不请求它们
    scenes = scene_sources(blacklist)
    if not sites and not any(isinstance(result.raw.get(s), Mapping) for s in scenes):
        logger.info("stills rescue: no source offers stills", number=query.number, skipped=dict(skipped))
        return {}
    logger.info(
        "stills rescue triggered",
        number=query.number,
        trigger=STILLS_GONE_TRIGGER,
        gone=len(report.gone),
        sites=sites,
        scenes=[s for s in scenes if s in result.raw],
    )
    recheck = images_hot.scraping.resource_recheck_hours if revalidate_remote else None
    policy = size_policy_from_config(images_hot.scraping)
    stamped: list[str] = []  # 带水印不采用的剧照 (javdb): 回合结束后从分组里去掉

    async def download(key: str, urls: list[str]) -> list[Path]:
        with resource_context(
            subject_kind="movie",
            subject_key=query.number,
            metadata_id=metadata_id,
            task_id=task_id,
            sites=ResourceSites.build({}, {}, {key: urls}),
        ):
            return await acquire_probe_first(
                store, urls, client, recheck_hours=recheck, size_policy=policy, stamped_out=stamped
            )

    with known_misses_scope(known_missing or ()):  # (fork)
        outcome = await rescue_stills(
            query,
            crawlers,
            result,
            sites=sites,
            scenes=scenes,
            skipped=skipped,
            snapshots=snapshots,
            attempted=attempted,
            download=download,
            stored_only=stored_only,
        )
    if known_missing is not None:
        known_missing |= misses_in(outcome.attempts)
    # 兜底补到的站排在分组最前: 显示与 NFO 取首组, 不能让失效的原分组继续排在前面 (与物化阶段的 winner_site_first 同一规则).
    if (reordered := winner_site_first(result.metadata.extrafanart_urls, outcome.winner)) is not None:
        result.metadata.extrafanart_urls = reordered
    if (kept := drop_stamped(result.metadata.extrafanart_urls, stamped)) is not None:
        result.metadata.extrafanart_urls = kept
    hashes: dict[str, str] = {}
    if outcome.observations or outcome.attempts:
        collector = ObservationCollector()
        collector.observations.extend(outcome.observations)
        collector.attempts.extend(outcome.attempts)
        hashes = await record_sources(collector)
    logger.info(
        "stills rescue finished",
        number=query.number,
        winner=outcome.winner,
        count=len(outcome.paths),
        reports=[(r.key, str(r.status), r.reason) for r in outcome.reports],
    )
    return hashes
