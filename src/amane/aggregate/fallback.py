"""聚合第三段: 兜底来源 (``SourceTrait.FALLBACK``) 的触发条件与身份核对. 纯函数, 不读配置与数据库.

兜底来源 (网页存档里的 DMM / 官网旧页等) 不进路由顺序与字段链, 引擎只在前两段结束后按需请求:

- 触发 (任一): 该类型路由里第一个权威来源本次没有结果 (DMM 下架 / 搜不到); 或聚合后简介、封面、缩略图、
  剧照、演员任一为空. 都不满足就不发任何兜底请求.
- 采用: 兜底结果与前两段主群 (``state.main_sites``; 没有主群时与已有标量) 逐站比对, 至少两个维度 (日期 / 时长 /
  演员 / 标题) 一致且没有任何维度冲突才算同一片; 比不出或有冲突一律丢弃, 记日志与任务结果 (不进审核).
  比对沿用站级身份核对的维度与容差 (``identity``), 这里只给出「兜底站对一组参照」的判定.
- 兜底来源不是权威来源, 不参与权威锚, 不会导致排除别的站.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..crawlers.models import MediaMetadata
from .identity import Dimension, SiteExclusion, SiteView, build_views, compare_views
from .models import AggregatedMetadata

MIN_AGREE_DIMENSIONS = 2
"""兜底结果至少要在这么多个维度上与参照一致才算同一片."""
RESOLVED_VIEW = "resolved"
"""没有主群时, 用已定值标量合成的参照视图的站名."""


class FallbackTrigger(StrEnum):
    PRIMARY_MISSING = "primary_missing"
    NO_PLOT = "no_plot"
    NO_POSTER = "no_poster"
    NO_THUMB = "no_thumb"
    NO_EXTRAFANART = "no_extrafanart"
    NO_ACTORS = "no_actors"


class FallbackReason(StrEnum):
    """兜底结果被丢弃的原因 (写进任务结果的 ``reason``)."""

    CONFLICT = "fallback_conflict"
    """与参照有维度冲突."""
    UNSURE = "fallback_unsure"
    """一致的维度不足两个, 比不出是不是同一片."""
    NO_REFERENCE = "fallback_no_reference"
    """前两段没有任何可比的参照."""


def missing_fields(result: AggregatedMetadata) -> list[FallbackTrigger]:
    """聚合后仍为空的关键字段 (简介 / 竖版封面 / 缩略图 / 剧照 / 演员)."""
    out: list[FallbackTrigger] = []
    if not result.plot:
        out.append(FallbackTrigger.NO_PLOT)
    if not result.poster_urls:
        out.append(FallbackTrigger.NO_POSTER)
    if not result.thumb_urls:
        out.append(FallbackTrigger.NO_THUMB)
    if not any(result.extrafanart_urls.values()):
        out.append(FallbackTrigger.NO_EXTRAFANART)
    if not result.actors:
        out.append(FallbackTrigger.NO_ACTORS)
    return out


def primary_missing(
    chain: Iterable[tuple[str, str]],
    usable: Mapping[str, MediaMetadata | None],
    authoritative: Collection[str],
) -> bool:
    """路由里第一个权威来源本次是否没有结果.

    ``chain`` 是 (站名, 节点键) 按路由顺序; 同站的多个语言节点只要有一个有结果就算有. 路由里没有权威来源时为假.
    """
    first: str | None = None
    found = False
    for site, key in chain:
        if first is None:
            if site not in authoritative:
                continue
            first = site
        if site == first and usable.get(key) is not None:
            found = True
    return first is not None and not found


def triggers(
    result: AggregatedMetadata,
    chain: Iterable[tuple[str, str]],
    usable: Mapping[str, MediaMetadata | None],
    authoritative: Collection[str],
) -> list[FallbackTrigger]:
    """本次是否该请求兜底来源: 返回触发原因, 空表示不请求."""
    out = [FallbackTrigger.PRIMARY_MISSING] if primary_missing(chain, usable, authoritative) else []
    return [*out, *missing_fields(result)]


def resolved_view(result: AggregatedMetadata) -> list[SiteView]:
    """没有主群时的参照: 把已定值的日期 / 时长 / 演员 / 标题合成一个站视图; 一项都没有时为空."""
    if not (
        result.title
        or result.release
        or result.release_physical
        or result.release_digital
        or result.runtime
        or result.actors
    ):
        return []
    meta = MediaMetadata(
        number=result.number,
        title=result.title,
        actors=list(result.actors),
        release=result.release,
        release_physical=result.release_physical,
        release_digital=result.release_digital,
        runtime=result.runtime,
    )
    return build_views([(RESOLVED_VIEW, meta)])


@dataclass
class FallbackExclusion(SiteExclusion):
    """被丢弃的兜底结果: 在站级排除记录上加丢弃原因."""

    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "reason": self.reason}


@dataclass(frozen=True)
class FallbackVerdict:
    site: str
    accepted: bool
    reason: FallbackReason | None
    agree: tuple[Dimension, ...] = ()
    conflict: tuple[Dimension, ...] = ()
    references: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    comparisons: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def to_exclusion(self) -> FallbackExclusion:
        """被丢弃的兜底结果记入任务结果的排除清单 (不是审核项: ``needs_review`` 恒为假)."""
        return FallbackExclusion(
            site=self.site,
            main_sites=list(self.references),
            conflicts_with=list(self.conflicts_with),
            dimensions=[str(dim) for dim in self.conflict],
            comparisons={k: {kk: list(vv) for kk, vv in v.items()} for k, v in self.comparisons.items()},
            differences=[],
            needs_review=False,
            reason=str(self.reason) if self.reason is not None else None,
        )


def judge_fallback(site: str, meta: MediaMetadata, references: Sequence[SiteView]) -> FallbackVerdict:
    """兜底结果 (站 ``site``) 对一组参照站视图的判定.

    各参照分别与它比对 (``identity.compare_views``): 一致维度取并集, 冲突维度取并集. 并集里没有冲突且至少
    ``MIN_AGREE_DIMENSIONS`` 个一致维度才算同一片; 有任一冲突丢弃 (哪怕只有一个维度 — 兜底来源是旧页, 宁缺毋滥);
    一致维度不足是「比不出」, 同样丢弃.
    """
    views = build_views([(site, meta)])
    if not references or not views:
        return FallbackVerdict(site, accepted=False, reason=FallbackReason.NO_REFERENCE)
    view = views[0]
    pairs = [(ref, compare_views(ref, view)) for ref in references]
    agree = tuple(dict.fromkeys(dim for _, pair in pairs for dim in pair.agree))
    conflict = tuple(dict.fromkeys(dim for _, pair in pairs for dim in pair.conflict))
    ref_sites = tuple(ref.site for ref in references)
    comparisons: dict[str, dict[str, list[str]]] = {
        ref.site: {"agree": [str(d) for d in pair.agree], "conflict": [str(d) for d in pair.conflict]}
        for ref, pair in pairs
        if pair.agree or pair.conflict
    }
    if conflict:
        return FallbackVerdict(
            site,
            accepted=False,
            reason=FallbackReason.CONFLICT,
            agree=agree,
            conflict=conflict,
            conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
            references=ref_sites,
            comparisons=comparisons,
        )
    if len(agree) < MIN_AGREE_DIMENSIONS:
        reason = FallbackReason.UNSURE if comparisons else FallbackReason.NO_REFERENCE
        return FallbackVerdict(
            site, accepted=False, reason=reason, agree=agree, references=ref_sites, comparisons=comparisons
        )
    return FallbackVerdict(site, accepted=True, reason=None, agree=agree, references=ref_sites, comparisons=comparisons)
