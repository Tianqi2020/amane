"""字段级比对记录: 取值站之外有多数站彼此一致、却与取值不同的字段, 只记录, 不改值也不进审核.

链首取值所属站之外、未被排除的其它站里, 若有 >=2 站彼此一致且与取值不一致, 记一条
``{field, chosen_site, chosen, majority: {value, sites}, values: {site: value}}``.
纯函数, 不读配置与数据库.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import date
from functools import partial
from typing import Any

from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
from .identity import DATE_AGREE_DAYS, norm_person_name, parse_date
from .models import AggregatedMetadata
from .reconcile import RUNTIME_TOLERANCE_MINUTES, ActorIdentity, name_lists_share_person, norm_text

MIN_MAJORITY_SITES = 2

type Value = str | int | list[str]

COMPARED_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.SERIES,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.ACTORS,
)

from .actor_merge import site_group  # noqa: E402


def _site_value(field: MetadataField, meta: MediaMetadata) -> Value | None:
    match field:
        case MetadataField.RELEASE:
            return meta.release_physical or meta.release_digital or meta.release or None
        case MetadataField.RUNTIME:
            return meta.runtime or None
        case MetadataField.DIRECTORS:
            return [d for d in meta.directors if d] or None
        case MetadataField.SERIES:
            return meta.series or None
        case MetadataField.STUDIO:
            return meta.studio or None
        case MetadataField.PUBLISHER:
            return meta.publisher or None
        case MetadataField.ACTORS:
            return [a.name for a in meta.actors if a.name] or None
        case _:
            return None


def _dates_agree(a: Value, b: Value) -> bool:
    x: date | None = parse_date(str(a))
    y: date | None = parse_date(str(b))
    return x is not None and y is not None and abs((x - y).days) <= DATE_AGREE_DAYS


def _runtimes_agree(a: Value, b: Value) -> bool:
    return isinstance(a, int) and isinstance(b, int) and abs(a - b) <= RUNTIME_TOLERANCE_MINUTES


def _texts_agree(a: Value, b: Value) -> bool:
    return isinstance(a, str) and isinstance(b, str) and norm_text(a) == norm_text(b)


def _name_sets_agree(a: Value, b: Value) -> bool:
    if not (isinstance(a, list) and isinstance(b, list)):
        return False
    return {norm_text(x) for x in a} == {norm_text(x) for x in b}


def _person_keys(name: str) -> set[str]:
    return {key} if (key := norm_person_name(name)) else set()


def _actors_agree(a: Value, b: Value, identity: ActorIdentity | None = None) -> bool:
    """有一个人相同即一致; 与身份核对共用 ``name_lists_share_person`` (名字写法加演员库实体: 正名与别名是同一人)."""
    if not (isinstance(a, list) and isinstance(b, list)):
        return False
    return name_lists_share_person(a, b, identity, name_keys=_person_keys)


_AGREE: dict[MetadataField, Callable[[Value, Value], bool]] = {
    MetadataField.RELEASE: _dates_agree,
    MetadataField.RUNTIME: _runtimes_agree,
    MetadataField.DIRECTORS: _name_sets_agree,
    MetadataField.SERIES: _texts_agree,
    MetadataField.STUDIO: _texts_agree,
    MetadataField.PUBLISHER: _texts_agree,
    MetadataField.ACTORS: _actors_agree,
}


def find_field_disagreements(
    result: AggregatedMetadata,
    nodes: Sequence[tuple[str, str]],
    usable: Mapping[str, MediaMetadata | None],
    actor_identity: ActorIdentity | None = None,
) -> list[dict[str, Any]]:
    """``nodes`` 是 (站名, cache_key) 按路由顺序, ``usable`` 是排除后的结果视图 (被排除的站为 None).

    同站多个语言节点取第一个有值的. 取值站由 ``result.field_sources`` 给出 (cache_key 折回站名).
    ``actor_identity`` (名字 → 演员库实体, 聚合已查好) 缺省时演员只按名字写法比.
    """
    site_of = {key: site for site, key in nodes}
    out: list[dict[str, Any]] = []
    for field in COMPARED_FIELDS:
        source_key = result.field_sources.get(field)
        chosen_site = site_of.get(source_key) if source_key else None
        if chosen_site is None:
            continue
        values: dict[str, Value] = {}
        for site, key in nodes:
            meta = usable.get(key)
            if meta is None or site in values:
                continue
            value = _site_value(field, meta)
            if value is not None:
                values[site] = value
        chosen = values.get(chosen_site)
        if chosen is None:
            continue
        agree = _AGREE[field]
        if field is MetadataField.ACTORS:
            agree = partial(_actors_agree, identity=actor_identity)
        clusters: list[list[str]] = []
        for site, value in values.items():
            # 与取值站同组 (数据同源, 如 dmm 与 r18dev) 的站不算独立来源, 不参与「多数」.
            if site == chosen_site or site_group(site) == site_group(chosen_site) or agree(chosen, value):
                continue
            for cluster in clusters:
                if agree(values[cluster[0]], value):
                    cluster.append(site)
                    break
            else:
                clusters.append([site])
        big = [c for c in clusters if len({site_group(x) for x in c}) >= MIN_MAJORITY_SITES]  # 按独立站点组计票
        if not big:
            continue
        majority = max(big, key=len)
        out.append(
            {
                "field": str(field),
                "chosen_site": chosen_site,
                "chosen": chosen,
                "majority": {"value": values[majority[0]], "sites": list(majority)},
                "values": dict(values),
            }
        )
    return out
