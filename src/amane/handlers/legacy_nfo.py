"""旧 NFO 导入: 把规则比对与大模型裁决落到聚合结果上, 并产出判定记录与需锁定的字段.

取值来自 NFO 的字段 (网上缺值、裁决选 NFO / 合并、待人工审核暂用 NFO) 与大模型裁决过的字段都加锁:
否则下一次普通刮削会用网上值覆盖, 判定白做. 人工审核经 ``update_metadata(MANUAL)`` 写入, 不受锁影响.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import FieldComparison, FieldValue, Verdict
from ..crawlers.models import FilmActor
from ..db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from ..db.repo_types import MetadataFields
from ..enums import MetadataField, SiteName
from ..llm.adjudicator import Choice, Ruling

NFO_SOURCE = str(SiteName.LOCAL_NFO)


@dataclass
class ImportOutcome:
    reviews: list[NfoFieldReview] = field(default_factory=list)
    locked: set[MetadataField] = field(default_factory=set)

    @property
    def pending(self) -> int:
        return sum(1 for r in self.reviews if r.status is NfoReviewStatus.PENDING)


def union_values(online: list[str], nfo: list[str]) -> list[str]:
    """网上值在前 (写法已归一), 再接 NFO 独有的项."""
    seen = set(online)
    return [*online, *(item for item in nfo if item not in seen)]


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
            meta.series = value
        case MetadataField.STUDIO, str():
            meta.studio = value
        case MetadataField.PUBLISHER, str():
            meta.publisher = value
        case MetadataField.RUNTIME, int():
            meta.runtime = value
        case MetadataField.TAGS, list():
            meta.tags = list(value)
        case MetadataField.DIRECTORS, list():
            meta.directors = list(value)
        case MetadataField.ACTORS, list():
            genders = {actor.name: actor.gender for actor in meta.actors}
            meta.actors = [
                FilmActor(name=name_) if name_ not in genders else FilmActor(name=name_, gender=genders[name_])
                for name_ in value
            ]
        case _:
            raise ValueError(f"value of type {type(value).__name__} does not fit field {name}")


_CHOICE: dict[Choice, NfoReviewChoice] = {
    Choice.NFO: NfoReviewChoice.NFO,
    Choice.ONLINE: NfoReviewChoice.ONLINE,
    Choice.UNION: NfoReviewChoice.UNION,
}


def chosen_value(choice: NfoReviewChoice, nfo: FieldValue, online: FieldValue) -> FieldValue:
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
            raise ValueError("custom value has no candidate")


def apply_import(
    meta: AggregatedMetadata,
    comparisons: Sequence[FieldComparison],
    rulings: Mapping[MetadataField, Ruling],
    *,
    min_confidence: float,
) -> ImportOutcome:
    """就地改写 ``meta`` 与其 ``field_sources``; ``rulings`` 缺项按无法判断处理."""
    outcome = ImportOutcome()
    for c in comparisons:
        match c.verdict:
            case Verdict.EMPTY | Verdict.AGREE | Verdict.ONLINE_ONLY:
                continue
            case Verdict.NFO_ONLY:
                assert c.nfo is not None
                set_field(meta, c.field, c.nfo)
                meta.field_sources[str(c.field)] = NFO_SOURCE
                outcome.locked.add(c.field)
            case Verdict.CONFLICT:
                assert c.nfo is not None and c.online is not None
                ruling = rulings.get(c.field)
                decided = (
                    ruling is not None and ruling.choice is not Choice.UNDECIDED and ruling.confidence >= min_confidence
                )
                if decided:
                    assert ruling is not None
                    choice: NfoReviewChoice | None = _CHOICE[ruling.choice]
                    value = chosen_value(_CHOICE[ruling.choice], c.nfo, c.online)
                    status = NfoReviewStatus.LLM
                else:
                    # 待人工期间沿用旧 NFO: 媒体服务器里看到的与导入前一致.
                    choice = None
                    value = c.nfo
                    status = NfoReviewStatus.PENDING
                set_field(meta, c.field, value)
                if choice is not NfoReviewChoice.ONLINE:
                    meta.field_sources[str(c.field)] = NFO_SOURCE
                outcome.locked.add(c.field)
                outcome.reviews.append(
                    NfoFieldReview(
                        metadata_id=0,
                        field=c.field,
                        status=status,
                        choice=choice,
                        nfo_value=c.nfo,
                        online_value=c.online,
                        evidence=dict(c.evidence),
                        confidence=ruling.confidence
                        if ruling is not None and ruling.choice is not Choice.UNDECIDED
                        else None,
                        reason=ruling.reason if ruling is not None else "",
                    )
                )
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
            return {"series": value}
        case MetadataField.STUDIO, str():
            return {"studio": value}
        case MetadataField.PUBLISHER, str():
            return {"publisher": value}
        case MetadataField.RUNTIME, int():
            return {"runtime": value}
        case MetadataField.TAGS, list():
            return {"tags": list(value)}
        case MetadataField.DIRECTORS, list():
            return {"directors": list(value)}
        case MetadataField.ACTORS, list():
            return {"actors": list(value)}
        case _:
            raise ValueError(f"字段 {name} 不接受 {type(value).__name__} 类型的值")
