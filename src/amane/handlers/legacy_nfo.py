"""旧 NFO 导入: 只在网上完全没有值时兜底.

(fork, 2026-12-19) 旧 NFO (刮削前就在的、旧软件写的 NFO) 不是可信来源 (用户 12-15 / 12-19): 它**只允许在「网上完全没有这个字段的值」时兜底,
并把字段来源标成 ``local_nfo``**; 不和网上值比谁对, 不触发待审, 不当一票, 不保护自己不被网上值替换. 所以这里没有「冲突三选一」、
大模型裁决、转人工、按来源顺序定值: 两边都有值时一律取网上的, 导入也不再产生判定行 (``NfoFieldReview``); 库里已有的旧判定行在下次刮削 /
重算时按新规则结案 (``replace_nfo_reviews``).
没读旧 NFO 文件的普通刮削用库里存的 NFO 快照走同一套兜底.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..aggregate.engine import ACTORS_UNKNOWN_NOTE
from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import FieldComparison, FieldValue, Verdict
from ..crawlers.models import FilmActor
from ..db.models import IdentityVerdict, NfoReviewChoice
from ..db.repo_types import MetadataFields
from ..enums import MetadataField, SiteName
from ..parsing.generated_tags import NfoTagRules, clean_imported_tags
from ..utils.name_key import is_placeholder_name, strip_custom_marker

NFO_SOURCE = str(SiteName.LOCAL_NFO)


def site_evidence(evidence: Mapping[str, FieldValue]) -> dict[str, FieldValue]:
    """判定行的站点证据 (去掉下划线开头的内部记录)."""
    return {key: value for key, value in evidence.items() if not key.startswith("_")}


@dataclass
class ImportOutcome:
    """旧 NFO 兜底的结果: 只有字段说明 (旧 NFO 兜底取了哪些字段、演员不详标记); 不再有判定行."""

    field_notes: dict[str, list[str]] = field(default_factory=dict)
    """字段 -> 取值过程的说明 (并入 ``AggregateResult.field_notes``, 进第二层 ``steps``): 网上没有演员名单时的「演员不详」."""
    filled: list[MetadataField] = field(default_factory=list)
    """网上没有值、取了旧 NFO 的值的字段 (来源记 ``local_nfo``)."""


@dataclass
class SnapshotImport:
    """没读旧 NFO 文件的刮削用库里的快照做的兜底: ``outcome`` 为 ``None`` 表示比对没成, 只补上了旧 NFO 独有的字段."""

    outcome: ImportOutcome | None


def union_values(online: list[str], nfo: list[str]) -> list[str]:
    """网上值在前 (写法已归一), 再接 NFO 独有的项 (人工审核选「并集」时用)."""
    seen = set(online)
    return [*online, *(item for item in nfo if item not in seen)]


def _real_directors(names: Iterable[object], own: Iterable[str | None] = ()) -> list[str]:
    """旧 NFO 里的导演去掉占位值 (空、纯符号、「監督不明」、与片商 / 发行商 / 系列同名), 与聚合路径同一口径."""
    own = tuple(own)
    return [n for n in names if isinstance(n, str) and not is_placeholder_name(n, same_as=own)]


def set_field(meta: AggregatedMetadata, name: MetadataField, value: FieldValue) -> None:
    """把一个比对字段的值写回聚合结果. 演员沿用网上同名项的性别."""
    match name, value:
        case MetadataField.TITLE, str():
            meta.title = value
        case MetadataField.PLOT, str():
            meta.plot = value
        case MetadataField.RELEASE, str():
            meta.release = value
        case MetadataField.SERIES, str():
            meta.series = strip_custom_marker(value)  # (fork)
        case MetadataField.STUDIO, str():
            meta.studio = value
        case MetadataField.PUBLISHER, str():
            meta.publisher = value
        case MetadataField.RUNTIME, int():
            meta.runtime = value
        case MetadataField.TAGS, list():
            meta.tags = list(value)
        case MetadataField.DIRECTORS, list():
            meta.directors = _real_directors(value, (meta.studio, meta.publisher, meta.series))
        case MetadataField.ACTORS, list():
            genders = {actor.name: actor.gender for actor in meta.actors}
            meta.actors = [
                FilmActor(name=name_) if name_ not in genders else FilmActor(name=name_, gender=genders[name_])
                for name_ in value
            ]
        case _:
            raise ValueError(f"value of type {type(value).__name__} does not fit field {name}")


def chosen_value(
    choice: NfoReviewChoice, nfo: FieldValue, online: FieldValue, majority: FieldValue | None = None
) -> FieldValue:
    """``majority`` 是多数站的值 (``FieldComparison.majority``); 有它时 ``CUSTOM`` 取它."""
    match choice:
        case NfoReviewChoice.NFO:
            return nfo
        case NfoReviewChoice.ONLINE:
            return online
        case NfoReviewChoice.UNION:
            if not isinstance(nfo, list) or not isinstance(online, list):
                raise ValueError("union applies to list fields only")
            return union_values(online, nfo)
        case NfoReviewChoice.CUSTOM:
            if majority is None:
                raise ValueError("custom value has no candidate")
            return majority


def clean_chosen_tags(
    field: MetadataField, value: FieldValue, rule_sets: Iterable[NfoTagRules], number: str
) -> FieldValue:
    """选定的候选值写库前再洗一遍标签: 旧记录里存的可能是还没清洗的生成型 / 拼坏标签; 其它字段与非列表值原样."""
    if field is MetadataField.TAGS and isinstance(value, list):
        return clean_imported_tags(value, rule_sets, number)
    return value


FIELD_COLUMN = {"extrafanart": "extrafanart_urls", "score": "scores"}
"""锁字段名与 ``Metadata`` 列名不同的两个; 其余同名."""


def fill_from_nfo(meta: AggregatedMetadata, c: FieldComparison) -> None:
    """网上没有值、只有旧 NFO 有值的字段: 取旧 NFO 的值, 来源记旧 NFO. 不需要裁决, 比对失败时也靠它补上这类字段."""
    assert c.verdict is Verdict.NFO_ONLY and c.nfo is not None
    if c.field is MetadataField.ACTORS:
        return  # 演员: 网上没有名单时旧 NFO 的人不直接写进名单 (旧 NFO 不是可靠来源), 见 ``fill_missing``
    set_field(meta, c.field, c.nfo)
    if _written_empty(meta, c.field):
        return  # 写下的值为空 (导演全是占位值被滤掉): 没有值就不记来源
    meta.field_sources[str(c.field)] = NFO_SOURCE


def _written_empty(meta: AggregatedMetadata, name: MetadataField) -> bool:
    value = getattr(meta, str(name), None)
    return value is None or value == "" or value == []


def fill_missing(
    meta: AggregatedMetadata, comparisons: Iterable[FieldComparison], skip: Iterable[MetadataField] = ()
) -> ImportOutcome:
    """就地改写 ``meta`` 与其 ``field_sources``: 只有旧 NFO 兜底.

    - 网上聚合没有、证据里某个身份通过的站有值 (``ONLINE_ONLY``): 取该站的值, 来源记该站 (不用旧 NFO);
    - 网上完全没有值、只有旧 NFO 有 (``NFO_ONLY``): 取旧 NFO 的值, 来源记旧 NFO. 演员例外 (用户 12-17 定): 网上没有名单时旧 NFO 的人也不采用,
      名单留空并标「演员不详」, 完整度的「演员」项能筛出来;
    - 两边都有值 (一致 / 不一致): 一律取网上的, 不动, 不留判定行.

    ``skip`` 里的字段 (用户锁着) 不碰.
    """
    outcome = ImportOutcome()
    skipped = set(skip)
    for c in comparisons:
        if c.field in skipped:
            continue
        match c.verdict:
            case Verdict.ONLINE_ONLY:
                if c.online_source is not None and c.online is not None and _written_empty(meta, c.field):
                    set_field(meta, c.field, c.online)
                    meta.field_sources[str(c.field)] = c.online_source
            case Verdict.NFO_ONLY:
                if c.field is MetadataField.ACTORS:
                    outcome.field_notes.setdefault(str(MetadataField.ACTORS), []).append(ACTORS_UNKNOWN_NOTE)
                    continue
                fill_from_nfo(meta, c)
                if not _written_empty(meta, c.field):
                    outcome.filled.append(c.field)
            case _:
                continue
    return outcome


def metadata_update(name: MetadataField, value: FieldValue) -> MetadataFields:
    """人工审核选定的值转成 ``update_metadata`` 的入参; 类型与字段不符时抛 ``ValueError``."""
    match name, value:
        case MetadataField.TITLE, str():
            return {"title": value}
        case MetadataField.PLOT, str():
            return {"plot": value}
        case MetadataField.RELEASE, str():
            return {"release": value}
        case MetadataField.SERIES, str():
            return {"series": strip_custom_marker(value)}  # (fork)
        case MetadataField.STUDIO, str():
            return {"studio": value}
        case MetadataField.PUBLISHER, str():
            return {"publisher": value}
        case MetadataField.RUNTIME, int():
            return {"runtime": value}
        case MetadataField.TAGS, list():
            return {"tags": list(value)}
        case MetadataField.DIRECTORS, list():
            return {"directors": _real_directors(value)}
        case MetadataField.ACTORS, list():
            return {"actors": list(value)}
        case _:
            raise ValueError(f"字段 {name} 不接受 {type(value).__name__} 类型的值")


# --- 身份待审的结论内容 (fork, A1: 旧 NFO 不再触发身份判断, 只留站级存疑用的数据类) ---


@dataclass(frozen=True)
class IdentityFinding:
    """差别很大且没能确认是同一部片: 记身份待审所需的全部内容."""

    verdict: IdentityVerdict
    confidence: float | None
    reason: str
    file_duration: float | None
    difference_reasons: list[str]
    differences: list[dict[str, Any]]
