"""旧 NFO 与网上聚合结果的逐字段比对.

只做规则层: 两边归一后一致、或只有一边有值的字段直接定值; 两边都有值且不同的字段标成冲突,
交给上层 (LLM 判定, 再不行转人工). 本模块纯函数, 不读配置与数据库.
网上取值以聚合结果为准 (字段链首个非空值, 分类字段已按治理规则折叠); 各站原值只作为判定证据.
"""

import dataclasses
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from .models import AggregatedMetadata

type FieldValue = str | int | list[str]

# 参与比对的字段: 与聚合的单源字段一致. 图片与评分不比对 (本地图片原地保留, 评分各站量表不同).
RECONCILE_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.TITLE,
    MetadataField.ACTORS,
    MetadataField.TAGS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.SERIES,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.PLOT,
)

LIST_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.ACTORS, MetadataField.TAGS, MetadataField.DIRECTORS})

# 时长在各站常差一两分钟 (片头片尾 / 取整), 不算冲突.
RUNTIME_TOLERANCE_MINUTES = 2


class Verdict(StrEnum):
    EMPTY = "empty"
    """两边都没有值."""
    AGREE = "agree"
    NFO_ONLY = "nfo_only"
    ONLINE_ONLY = "online_only"
    CONFLICT = "conflict"
    RULED = "ruled"
    """两边都有值且不同, 但字段有确定的取舍规则 (发行日期), 不交给大模型: 取值见 ``decided``."""


@dataclass(frozen=True)
class FieldComparison:
    field: MetadataField
    verdict: Verdict
    nfo: FieldValue | None
    online: FieldValue | None
    # 网上各站给出的非空原值, 按站点名; 只作判定证据, 不参与 verdict.
    # 类体里 ``field`` 是下面的数据类字段名, 工厂只能经模块名取 (否则类型检查器判为未绑定).
    evidence: dict[str, FieldValue] = dataclasses.field(default_factory=dict)
    # 仅 ``Verdict.RULED``: 规则定下的值与依据 (写进判定记录的说明).
    decided: FieldValue | None = None
    rule: str = ""

    @property
    def resolved(self) -> FieldValue | None:
        """规则层能定的值; 冲突返回 None.

        一致时取网上值: 它已经过别名与分类规则归一, 写法与库里其它条目一致.
        """
        match self.verdict:
            case Verdict.AGREE | Verdict.ONLINE_ONLY:
                return self.online
            case Verdict.NFO_ONLY:
                return self.nfo
            case Verdict.RULED:
                return self.decided
            case Verdict.EMPTY | Verdict.CONFLICT:
                return None


def norm_text(value: str) -> str:
    """全半角、大小写、空白与标点差异不算不同."""
    text = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _field_value(meta: MediaMetadata | AggregatedMetadata, name: MetadataField) -> FieldValue | None:
    match name:
        case MetadataField.TITLE:
            value: FieldValue | None = meta.title
        case MetadataField.ACTORS:
            value = [actor.name for actor in meta.actors]
        case MetadataField.TAGS:
            value = list(meta.tags)
        case MetadataField.RELEASE:
            value = meta.release
        case MetadataField.RUNTIME:
            value = meta.runtime
        case MetadataField.DIRECTORS:
            value = list(meta.directors)
        case MetadataField.SERIES:
            value = meta.series
        case MetadataField.STUDIO:
            value = meta.studio
        case MetadataField.PUBLISHER:
            value = meta.publisher
        case MetadataField.PLOT:
            value = meta.plot
        case _:
            raise ValueError(f"field {name} is not reconciled")
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, list):
        items = [item for item in value if item.strip()]
        return items or None
    return value


def values_agree(name: MetadataField, a: FieldValue, b: FieldValue) -> bool:
    if isinstance(a, int) and isinstance(b, int):
        if name is MetadataField.RUNTIME:
            return abs(a - b) <= RUNTIME_TOLERANCE_MINUTES
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        # 列表按集合比较: 顺序不同不算冲突.
        return {norm_text(x) for x in a} == {norm_text(x) for x in b}
    if isinstance(a, str) and isinstance(b, str):
        return norm_text(a) == norm_text(b)
    return False


def compare_field(
    name: MetadataField,
    nfo: FieldValue | None,
    online: FieldValue | None,
    evidence: Mapping[str, FieldValue] | None = None,
) -> FieldComparison:
    if nfo is None and online is None:
        verdict = Verdict.EMPTY
    elif online is None:
        verdict = Verdict.NFO_ONLY
    elif nfo is None:
        verdict = Verdict.ONLINE_ONLY
    elif values_agree(name, nfo, online):
        verdict = Verdict.AGREE
    else:
        verdict = Verdict.CONFLICT
    return FieldComparison(field=name, verdict=verdict, nfo=nfo, online=online, evidence=dict(evidence or {}))


def compare_release(
    nfo: str | None,
    online: AggregatedMetadata | None,
    evidence: Mapping[str, FieldValue] | None = None,
) -> FieldComparison:
    """发行日期按规则定值, 不调大模型.

    旧 NFO 的日期等于网上实体日或配信日任一, 就算一致 (取网上 ``release``, 实体优先);
    都不等时: 网上有实体日用实体日, 否则用 NFO (旧 MDCx 取自 DVD 页, 视为实体日), 否则用配信日.
    """
    physical = online.release_physical if online is not None else None
    digital = online.release_digital if online is not None else None
    online_release = online.release if online is not None else None
    candidates = [value for value in (physical, digital, online_release) if value]
    if nfo is None or not candidates:
        return compare_field(MetadataField.RELEASE, nfo, online_release, evidence)
    if any(values_agree(MetadataField.RELEASE, nfo, value) for value in candidates):
        return FieldComparison(
            field=MetadataField.RELEASE,
            verdict=Verdict.AGREE,
            nfo=nfo,
            online=online_release,
            evidence=dict(evidence or {}),
        )
    if physical:
        decided, rule = physical, "网上有实体发售日, 取实体发售日"
    else:
        decided, rule = nfo, "网上只有配信日, 旧 NFO 的日期取自实体版, 沿用旧 NFO"
    return FieldComparison(
        field=MetadataField.RELEASE,
        verdict=Verdict.RULED,
        nfo=nfo,
        online=online_release,
        evidence=dict(evidence or {}),
        decided=decided,
        rule=rule,
    )


def reconcile(
    nfo: MediaMetadata,
    online: AggregatedMetadata | None,
    site_results: Mapping[str, MediaMetadata] | None = None,
) -> list[FieldComparison]:
    """``online`` 为 None 表示网上一个来源都没有结果, 此时全部字段取 NFO.

    ``site_results`` 是网上各站的原始结果 (不含旧 NFO 自身), 用于给冲突字段附上逐站证据.
    """
    out: list[FieldComparison] = []
    for name in RECONCILE_FIELDS:
        evidence: dict[str, FieldValue] = {}
        for site, result in (site_results or {}).items():
            value = _field_value(result, name)
            if value is not None:
                evidence[site] = value
        nfo_value = _field_value(nfo, name)
        if name is MetadataField.RELEASE:
            out.append(compare_release(nfo_value if isinstance(nfo_value, str) else None, online, evidence))
            continue
        out.append(
            compare_field(
                name,
                nfo_value,
                _field_value(online, name) if online is not None else None,
                evidence,
            )
        )
    return out


# --- 「是不是这部片」: 差别很大的判定 ---

IDENTITY_FILE_RUNTIME_GAP_MINUTES = 5
"""文件实际时长与网上时长相差超过它, 且与 NFO 时长相差不超过它: 文件站在 NFO 一边."""

IDENTITY_MIN_CONFLICTING_ITEMS = 2
"""发行日期 / 时长 / 片商发行商三项里至少这么多项冲突才算差别很大."""


class DifferenceReason(StrEnum):
    ACTORS_DISJOINT = "actors_disjoint"
    """演员两边都非空, 归一后没有交集."""
    MULTIPLE_FIELDS = "multiple_fields"
    """发行日期 / 时长 / 片商发行商里多项冲突."""
    FILE_RUNTIME = "file_runtime"
    """视频文件的实际时长与 NFO 相符、与网上不符."""
    SOURCE_CONFLICT = "source_conflict"
    """网上来源之间认成了不同的片, 站级身份核对没有足够把握排除 (平票 / 权威来源之间冲突 / 会排掉路由第一站)."""


@dataclass(frozen=True)
class DifferenceAssessment:
    reasons: tuple[DifferenceReason, ...] = ()
    conflicting_fields: tuple[MetadataField, ...] = ()
    """多项冲突时是哪几项 (时长 / 发行日期 / 片商; 片商代表片商与发行商合并的一项)."""

    @property
    def large(self) -> bool:
        return bool(self.reasons)


def _by_field(comparisons: Sequence[FieldComparison]) -> dict[MetadataField, FieldComparison]:
    return {c.field: c for c in comparisons}


def _norm_set(value: FieldValue | None) -> set[str]:
    if isinstance(value, list):
        return {n for item in value if (n := norm_text(item))}
    if isinstance(value, str):
        n = norm_text(value)
        return {n} if n else set()
    return set()


def _actor_key_sets(value: FieldValue | None) -> list[set[str]]:
    """演员名单 → 每人一组比较键 (规范名与括号别名各一个): ``木下ひまり（花沢ひまり）`` 与 ``木下ひまり`` 是同一人."""
    if not isinstance(value, list):
        return []
    out: list[set[str]] = []
    for item in value:
        canonical, aliases = split_actor_aliases(normalize_actor_name(item))
        keys = {key for piece in (item, canonical, *aliases) if (key := norm_text(piece))}
        if keys:
            out.append(keys)
    return out


def _actors_share_person(a: FieldValue | None, b: FieldValue | None) -> bool:
    right = _actor_key_sets(b)
    return any(keys & other for keys in _actor_key_sets(a) for other in right)


EXPLAINABLE_RELEASE_GAP_DAYS = 180
"""网上只有配信日时, NFO 的 (实体) 日期与它相差不超过这么多天才算可解释; 差好几年多半不是同一部片."""


def _release_explainable(comparison: FieldComparison) -> bool:
    if comparison.field is not MetadataField.RELEASE or comparison.decided != comparison.nfo:
        return False
    try:
        nfo = date.fromisoformat(str(comparison.nfo).replace("/", "-"))
        online = date.fromisoformat(str(comparison.online).replace("/", "-"))
    except ValueError:
        return False
    return abs((nfo - online).days) <= EXPLAINABLE_RELEASE_GAP_DAYS


def assess_difference(
    comparisons: Sequence[FieldComparison],
    file_duration_seconds: float | None = None,
    primary_actors: Sequence[str] | None = None,
) -> DifferenceAssessment:
    """旧 NFO 与网上结果差别是否大到要先确认「刮到的是不是这部片」. 标题不计入 (译文差异是常态).

    满足任一即为差别很大:
    - 演员两边都非空且没有交集 (网上一侧给了 ``primary_actors`` 就用它: 聚合前主选来源的原始名单, 不用合并后的名单,
      免得多源补进的人把「完全不同的一批人」掩盖成有交集);
    - 发行日期 (NFO 日期等于网上实体日或配信日任一不算; 网上只有配信日、NFO 是实体日这类可解释的差别也不算)、
      时长、片商 (片商与发行商合并为一项: 两边各取两者的并集, 没有交集才算冲突) 三项里
      至少 ``IDENTITY_MIN_CONFLICTING_ITEMS`` 项冲突;
    - 文件时长已知、网上时长已知, 与网上相差超过 ``IDENTITY_FILE_RUNTIME_GAP_MINUTES`` 分钟, 同时与 NFO 时长
      相差不超过它.
    """
    cmp = _by_field(comparisons)
    reasons: list[DifferenceReason] = []
    fields: list[MetadataField] = []

    actors = cmp.get(MetadataField.ACTORS)
    if actors is not None:
        online_actors: FieldValue | None = list(primary_actors) if primary_actors else actors.online
        if _norm_set(actors.nfo) and _norm_set(online_actors) and not _actors_share_person(actors.nfo, online_actors):
            reasons.append(DifferenceReason.ACTORS_DISJOINT)

    for name in (MetadataField.RELEASE, MetadataField.RUNTIME):
        c = cmp.get(name)
        if c is None:
            continue
        # 发行日期: 与网上实体日和配信日都不等 (RULED) 才算冲突; 网上只有配信日、NFO 沿用实体日 (decided 即 NFO)
        # 且两者相差不超过 ``EXPLAINABLE_RELEASE_GAP_DAYS`` 天时, 是日期不同但可解释, 不计入.
        if c.verdict is Verdict.CONFLICT or (c.verdict is Verdict.RULED and not _release_explainable(c)):
            fields.append(name)
    studio, publisher = cmp.get(MetadataField.STUDIO), cmp.get(MetadataField.PUBLISHER)
    nfo_makers = _norm_set(studio.nfo if studio else None) | _norm_set(publisher.nfo if publisher else None)
    online_makers = _norm_set(studio.online if studio else None) | _norm_set(publisher.online if publisher else None)
    if nfo_makers and online_makers and not nfo_makers & online_makers:
        fields.append(MetadataField.STUDIO)
    if len(fields) >= IDENTITY_MIN_CONFLICTING_ITEMS:
        reasons.append(DifferenceReason.MULTIPLE_FIELDS)
    else:
        fields = []

    runtime = cmp.get(MetadataField.RUNTIME)
    if (
        file_duration_seconds is not None
        and runtime is not None
        and isinstance(runtime.nfo, int)
        and isinstance(runtime.online, int)
    ):
        file_minutes = file_duration_seconds / 60
        gap = IDENTITY_FILE_RUNTIME_GAP_MINUTES
        if abs(file_minutes - runtime.online) > gap and abs(file_minutes - runtime.nfo) <= gap:
            reasons.append(DifferenceReason.FILE_RUNTIME)

    return DifferenceAssessment(reasons=tuple(reasons), conflicting_fields=tuple(fields))
