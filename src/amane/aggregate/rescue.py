"""聚合第三段: 兜底来源 (``SourceTrait.RESCUE``) 的触发条件、身份核对与证据过滤. 纯函数, 不读配置与数据库.

兜底来源 (网页存档里的 DMM / 官网旧页、avbase 的演员等; 不是 main 上「前缀路由兜底放行」的那个兜底) 不进路由顺序与字段链,
引擎只在前两段结束后按需请求:

- 触发 (任一): 该类型路由里第一个权威来源本次没有结果 (DMM 下架 / 搜不到); 或聚合后简介、封面、缩略图、
  剧照、演员任一为空 (演员「空」= 没有一个非男优). 都不满足就不发任何兜底请求.
- 按站: 某兜底站只有在它的允许字段里至少有一个当前为空 (``empty_fields``) 时才请求.
- 采用: 兜底结果与前两段主群 (``state.main_sites``; 没有主群时与已有标量) 逐站比对, 至少两个维度 (日期 / 时长 /
  演员 / 标题) 一致且没有任何维度冲突才算同一片; 比不出或有冲突一律丢弃, 记日志与任务结果 (不进审核).
  比对沿用站级身份核对的维度与容差 (``identity``), 这里只给出「兜底站对一组参照」的判定.
- 兜底来源不是权威来源, 不参与权威锚, 不会导致排除别的站.
- 兜底站没被采用的字段不当证据: ``evidence_raw`` 把兜底站的快照裁成只剩被采用的字段, 凡是「拿各站快照互相印证」的比对
  (旧 NFO 比对、站点分票、打码还原的对照文本 / 标签) 都先过它.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..crawlers.models import MediaMetadata
from ..crawlers.site_roles import RESCUE_SOURCE_IDS
from ..enums import ActorGender, MetadataField
from .identity import Dimension, SiteExclusion, SiteView, build_views, compare_views
from .models import AggregatedMetadata

MIN_AGREE_DIMENSIONS = 2
"""兜底结果至少要在这么多个维度上与参照一致才算同一片."""
RESOLVED_VIEW = "resolved"
"""没有主群时, 用已定值标量合成的参照视图的站名."""


class RescueTrigger(StrEnum):
    PRIMARY_MISSING = "primary_missing"
    NO_PLOT = "no_plot"
    NO_POSTER = "no_poster"
    NO_THUMB = "no_thumb"
    NO_EXTRAFANART = "no_extrafanart"
    NO_ACTORS = "no_actors"


class RescueReason(StrEnum):
    """兜底结果被丢弃的原因 (写进任务结果的 ``reason``)."""

    CONFLICT = "rescue_conflict"
    """与参照有维度冲突."""
    UNSURE = "rescue_unsure"
    """一致的维度不足两个, 比不出是不是同一片."""
    NO_REFERENCE = "rescue_no_reference"
    """前两段没有任何可比的参照."""


def has_non_male_actor(result: AggregatedMetadata) -> bool:
    """名单里是否有至少一个非男优 (性别未知算非男优). 判断前调用方先借各站性别 (``_fill_actor_genders``)."""
    return any(item.gender != ActorGender.MALE for item in result.actors)


def missing_fields(result: AggregatedMetadata) -> list[RescueTrigger]:
    """聚合后仍为空的关键字段 (简介 / 竖版封面 / 缩略图 / 剧照 / 演员); 演员「空」= 没有一个非男优."""
    out: list[RescueTrigger] = []
    if not result.plot:
        out.append(RescueTrigger.NO_PLOT)
    if not result.poster_urls:
        out.append(RescueTrigger.NO_POSTER)
    if not result.thumb_urls:
        out.append(RescueTrigger.NO_THUMB)
    if not any(result.extrafanart_urls.values()):
        out.append(RescueTrigger.NO_EXTRAFANART)
    if not has_non_male_actor(result):
        out.append(RescueTrigger.NO_ACTORS)
    return out


def empty_fields(result: AggregatedMetadata) -> frozenset[MetadataField]:
    """第三段能补的字段里当前为空的: 标量 = 没有 ``field_sources`` 且值为空; 封面 / 缩略图 / 剧照 = 整项为空; 演员 = 没有非男优."""
    out: set[MetadataField] = set()
    scalars: dict[MetadataField, object] = {
        MetadataField.TITLE: result.title,
        MetadataField.RELEASE: result.release,
        MetadataField.RUNTIME: result.runtime,
        MetadataField.DIRECTORS: result.directors,
        MetadataField.SERIES: result.series,
        MetadataField.STUDIO: result.studio,
        MetadataField.PUBLISHER: result.publisher,
        MetadataField.PLOT: result.plot,
        MetadataField.TAGS: result.tags,
    }
    out.update(name for name, value in scalars.items() if name not in result.field_sources and not value)
    if not result.poster_urls:
        out.add(MetadataField.POSTER_URLS)
    if not result.thumb_urls:
        out.add(MetadataField.THUMB_URLS)
    if not any(result.extrafanart_urls.values()):
        out.add(MetadataField.EXTRAFANART)
    if not has_non_male_actor(result):
        out.add(MetadataField.ACTORS)
    return frozenset(out)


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
) -> list[RescueTrigger]:
    """本次是否该请求兜底来源: 返回触发原因, 空表示不请求."""
    out = [RescueTrigger.PRIMARY_MISSING] if primary_missing(chain, usable, authoritative) else []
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
class RescueExclusion(SiteExclusion):
    """被丢弃的兜底结果: 在站级排除记录上加丢弃原因."""

    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "reason": self.reason}


@dataclass(frozen=True)
class RescueVerdict:
    site: str
    accepted: bool
    reason: RescueReason | None
    agree: tuple[Dimension, ...] = ()
    conflict: tuple[Dimension, ...] = ()
    references: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    comparisons: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def to_exclusion(self) -> RescueExclusion:
        """被丢弃的兜底结果记入任务结果的排除清单 (不是审核项: ``needs_review`` 恒为假)."""
        return RescueExclusion(
            site=self.site,
            main_sites=list(self.references),
            conflicts_with=list(self.conflicts_with),
            dimensions=[str(dim) for dim in self.conflict],
            comparisons={k: {kk: list(vv) for kk, vv in v.items()} for k, v in self.comparisons.items()},
            differences=[],
            needs_review=False,
            reason=str(self.reason) if self.reason is not None else None,
        )


def judge_rescue(site: str, meta: MediaMetadata, references: Sequence[SiteView]) -> RescueVerdict:
    """兜底结果 (站 ``site``) 对一组参照站视图的判定.

    各参照分别与它比对 (``identity.compare_views``): 一致维度取并集, 冲突维度取并集. 并集里没有冲突且至少
    ``MIN_AGREE_DIMENSIONS`` 个一致维度才算同一片; 有任一冲突丢弃 (哪怕只有一个维度 — 兜底来源是旧页, 宁缺毋滥);
    一致维度不足是「比不出」, 同样丢弃.
    """
    views = build_views([(site, meta)])
    if not references or not views:
        return RescueVerdict(site, accepted=False, reason=RescueReason.NO_REFERENCE)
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
        return RescueVerdict(
            site,
            accepted=False,
            reason=RescueReason.CONFLICT,
            agree=agree,
            conflict=conflict,
            conflicts_with=tuple(ref.site for ref, pair in pairs if pair.conflict),
            references=ref_sites,
            comparisons=comparisons,
        )
    if len(agree) < MIN_AGREE_DIMENSIONS:
        reason = RescueReason.UNSURE if comparisons else RescueReason.NO_REFERENCE
        return RescueVerdict(
            site, accepted=False, reason=reason, agree=agree, references=ref_sites, comparisons=comparisons
        )
    return RescueVerdict(site, accepted=True, reason=None, agree=agree, references=ref_sites, comparisons=comparisons)


# 快照里始终保留的键: 番号 (模型必填)、来源网址 / 外部 ID / 存档引用 (描述来源本身, 不是对影片的陈述).
_EVIDENCE_KEEP = frozenset({"number", "source_url", "external_id", "archive"})
_FIELD_KEYS: dict[str, tuple[str, ...]] = {
    str(MetadataField.RELEASE): ("release", "release_physical", "release_digital"),
    str(MetadataField.SCORE): ("score", "score_max", "score_count"),
}
_ACTORS = str(MetadataField.ACTORS)


def evidence_raw(
    raw: Mapping[str, Mapping[str, Any]],
    field_sources: Mapping[str, str],
    field: str | MetadataField | None = None,
    *,
    rescue_ids: Collection[str] = RESCUE_SOURCE_IDS,
    added_actors: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """拿「各站快照互相印证」前先过这一道: 兜底站的快照只保留它被采用的字段, 其余剔除; 非兜底站原样.

    兜底站没被采用的字段 (身份核对通过只说明「是同一部」, 不说明它每个字段都可信) 不能给别的字段当证据, 也不能凑够
    「几个站一致」的票数. 被采用 = ``field_sources[字段] == 该键``; 演员被补入 (``added_actors`` 里有该键给出的人, 名单头仍是别的站) 的也算,
    保留的演员只剩被补入的人. 给了 ``field`` 时只看该字段: 兜底站没采用它就整个站不出现.
    快照键带语言后缀时按站名 (去掉后缀) 判兜底站.
    """
    wanted = str(field) if field is not None else None
    out: dict[str, dict[str, Any]] = {}
    for key, snapshot in raw.items():
        if key.split(":", 1)[0] not in rescue_ids:
            out[key] = dict(snapshot)
            continue
        adopted = {name for name, source in field_sources.items() if source == key}
        added = {name for name, keys in (added_actors or {}).items() if key in keys}
        if added:
            adopted.add(_ACTORS)
        if wanted is not None:
            if wanted not in adopted:
                continue
            adopted = {wanted}
        kept: dict[str, Any] = {k: v for k, v in snapshot.items() if k in _EVIDENCE_KEEP}
        for name in adopted:
            for attr in _FIELD_KEYS.get(name, (name,)):
                if attr in snapshot:
                    kept[attr] = snapshot[attr]
        if added and _ACTORS not in {n for n, src in field_sources.items() if src == key}:
            kept[_ACTORS] = [a for a in snapshot.get(_ACTORS) or [] if _actor_name(a) in added]
        out[key] = kept
    return out


def _actor_name(item: object) -> str | None:
    if isinstance(item, Mapping):
        name = item.get("name")
        return name if isinstance(name, str) else None
    return item if isinstance(item, str) else None
