"""旧 NFO 与网上聚合结果的逐字段比对.

只做规则层: 两边归一后一致、或只有一边有值的字段直接定值; 两边都有值且不同的字段标成冲突,
交给上层 (LLM 判定, 再不行转人工). 本模块纯函数, 不读配置与数据库.
网上取值以聚合结果为准 (字段链首个非空值, 分类字段已按治理规则折叠); 各站原值只作为判定证据.
"""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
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


@dataclass(frozen=True)
class FieldComparison:
    field: MetadataField
    verdict: Verdict
    nfo: FieldValue | None
    online: FieldValue | None
    # 网上各站给出的非空原值, 按站点名; 只作判定证据, 不参与 verdict.
    evidence: dict[str, FieldValue] = field(default_factory=dict)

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
            case Verdict.EMPTY | Verdict.CONFLICT:
                return None


def _norm_text(value: str) -> str:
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
        return {_norm_text(x) for x in a} == {_norm_text(x) for x in b}
    if isinstance(a, str) and isinstance(b, str):
        return _norm_text(a) == _norm_text(b)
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
        out.append(
            compare_field(
                name,
                _field_value(nfo, name),
                _field_value(online, name) if online is not None else None,
                evidence,
            )
        )
    return out
