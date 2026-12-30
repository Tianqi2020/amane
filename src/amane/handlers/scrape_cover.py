"""(fork) 封面兜底: 刮削物化完图片后的「只补封面」回合 (接在 ``handlers/scrape.py`` 的剧照回合之后).

封面一张都没下到 (``MaterializedImages.cover_missing``) 时: 挑允许补封面的兜底来源 (``aggregate.cover_rescue.cover_sources``) → 请求并做身份核对 →
新地址排在封面候选最前重新物化 (``rematerialize``, 海报随新封面重新裁切) → 改 ``AggregateResult`` (封面候选与来源、raw 带 ``_rescue``、兜底报告).
(fork) 找不到横版封套、但下到了首轮没有的大竖图时, 采用那次物化的结果 (竖图只作海报, 封套仍空).
本回合真请求到的观测 / 尝试另写一次第一层 (``record_sources``). 封面字段锁着时不跑. 任何异常只记日志, 不影响刮削.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..aggregate.cover_rescue import COVER_GONE_TRIGGER, PORTRAIT_ONLY, cover_sources, rescue_cover
from ..aggregate.models import ObservationCollector
from ..enums import MetadataField
from ..sources.answered import known_misses_scope  # (fork)

if TYPE_CHECKING:
    from ..aggregate.engine import CrawlerLike
    from ..aggregate.models import AggregateResult
    from ..crawlers.models import SearchQuery
    from ..media.pipeline import MaterializedImages

logger = structlog.get_logger()

_THUMB = str(MetadataField.THUMB_URLS)

type Rematerialize = Callable[[list[str], Mapping[str, str]], Awaitable["MaterializedImages"]]
"""``rematerialize(封面候选, 新地址 -> 站键)``: 用这组封面候选把图片重新物化一次."""


@dataclass
class CoverOutcome:
    """本回合写进第一层的 ``{站键: 快照哈希}``, 以及补到封面 (或只补到大竖图海报) 时重新物化的结果 (没补到为 ``None``)."""

    hashes: dict[str, str] = field(default_factory=dict)
    images: MaterializedImages | None = None


def with_thumb_sources(
    item_sources: Mapping[str, Mapping[str, str]], thumb_sources: Mapping[str, str] | None
) -> dict[str, dict[str, str]]:
    """``item_sources`` 的副本, 封面一项并上 ``thumb_sources`` (新候选出自的站); 没有新候选时原样复制."""
    out = {name: dict(sources) for name, sources in item_sources.items()}
    if thumb_sources:
        out[_THUMB] = {**out.get(_THUMB, {}), **thumb_sources}
    return out


async def run_cover_round(
    *,
    missing: bool,
    locked: Collection[str],
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    result: AggregateResult,
    rescue_sites: Sequence[str],
    rescue_fields: Mapping[str, Collection[MetadataField]],
    rescue_ids: Collection[str],
    on_demand: Collection[str],
    snapshots: Mapping[str, dict] | None,
    rematerialize: Rematerialize,
    record_sources: Callable[[ObservationCollector], Awaitable[dict[str, str]]],
    stored_only: Collection[str] = (),
    known_missing: set[str] | None = None,
    has_poster: bool = False,
) -> CoverOutcome:
    """跑一次「只补封面」回合 (``missing`` 为假或封面锁着时什么都不做). 不抛异常.

    ``stored_only``: ``rescue_sites`` 里这次不许请求的站 (限定范围的刮削), 只读 ``snapshots`` 里它们的快照.
    ``known_missing``: 已答过「没有」、这次不再请求的站键.
    ``has_poster``: (fork) 首轮已有下到的海报 (``cover_orient.has_real_poster``); 有时不用大竖图换掉它."""
    out = CoverOutcome()
    portrait: MaterializedImages | None = None
    if not missing:
        return out
    if _THUMB in locked:
        logger.info("cover rescue skipped: thumb locked", number=query.number)
        return out
    try:
        sites = cover_sources(rescue_sites, rescue_fields, rescue_ids=rescue_ids, on_demand=on_demand)
        if not sites:
            logger.info("cover rescue: no source offers covers", number=query.number)
            return out
        logger.info("cover rescue triggered", number=query.number, trigger=COVER_GONE_TRIGGER, sites=sites)

        async def retry(key: str, urls: list[str]) -> bool | str:
            nonlocal portrait
            thumbs = [*urls, *(u for u in result.metadata.thumb_urls if u not in urls)]
            images = await rematerialize(thumbs, dict.fromkeys(urls, key))
            if not images.cover_missing:
                out.images = images
                return True
            # (fork) 海报取的是这个站的新地址 = 没有横版封套时挑中了大竖图 (``cover_orient.pick_portrait``; 小竖图不会进海报)
            if portrait is None and not has_poster and images.poster_urls[:1] and images.poster_urls[0] in urls:
                portrait = images
                return PORTRAIT_ONLY
            return False

        with known_misses_scope(known_missing or ()):  # (fork)
            outcome = await rescue_cover(
                query,
                crawlers,
                result,
                sites=sites,
                snapshots=snapshots,
                attempted=result.metadata.thumb_urls,
                retry=retry,
                stored_only=stored_only,
            )
        out.images = out.images or portrait  # (fork)
        if outcome.observations or outcome.attempts:
            collector = ObservationCollector()
            collector.observations.extend(outcome.observations)
            collector.attempts.extend(outcome.attempts)
            out.hashes = await record_sources(collector)
        logger.info(
            "cover rescue finished",
            number=query.number,
            winner=outcome.winner,
            reports=[(r.key, str(r.status), r.reason) for r in outcome.reports],
        )
    except Exception as exc:
        task_issues.warn("补封面回合", query.number, exc)
        logger.exception("cover rescue round failed", number=query.number)
    return out
