"""字段级比对记录: 取值站之外有多数站彼此一致、却与取值不同的字段, 只记录, 不改值也不进审核.

链首取值所属站之外、未被排除的其它站里, 若有 >=2 站彼此一致且与取值不一致, 记一条
``{field, chosen_site, chosen, majority: {value, sites}, values: {site: value}}``.
纯函数, 不读配置与数据库.

(fork) 商品级字段 (发售日、片长、片商、发行商) 只与取值站同版次的站比: 版次不同 (``kinds`` 按 ``edition_decision`` 的分组) 或被降级
(同作品不同商品) 的站给的是另一件商品的值, 不算「多数」. 片长与用户文件实测片长贴合 (``tight_window``) 时不记: 文件就是这一版.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date
from functools import partial
from typing import Any

from ..crawlers.editions import EditionKind, tight_window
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

PRODUCT_LEVEL: frozenset[MetadataField] = frozenset(
    {MetadataField.RELEASE, MetadataField.RUNTIME, MetadataField.STUDIO, MetadataField.PUBLISHER}
)
"""(fork) 随商品 (版次) 而变的字段: 只与同版次的站比."""


def edition_group(kind: EditionKind | None) -> str:
    """(fork) 版次分组: 包装版与普通版内容相同, 算一组; 没判出版次的按普通版."""
    if kind is None or kind is EditionKind.PACKAGING:
        return EditionKind.STANDARD.value
    return kind.value


def runtime_matches_file(chosen: object, file_minutes: float | None) -> bool:
    """(fork) 取到的片长与文件实测片长贴合."""
    return isinstance(chosen, int) and file_minutes is not None and abs(chosen - file_minutes) <= tight_window(chosen)


def stored_row_in_scope(
    field: str,
    chosen_site: str,
    values: Mapping[str, object],
    majority_sites: Sequence[str],
    *,
    group_of_site: Mapping[str, str],
    demoted_sites: Collection[str],
    file_minutes: float | None,
) -> bool:
    """(fork) 已记下的比对记录按现行范围复核, 不必重刮: 片长与文件贴合时不再算; 商品级字段只数与取值站同版次、未降级的多数站."""
    try:
        name = MetadataField(field)
    except ValueError:
        return True
    if name is MetadataField.RUNTIME and runtime_matches_file(values.get(chosen_site), file_minutes):
        return False
    if name not in PRODUCT_LEVEL:
        return True
    standard = edition_group(None)
    chosen_group = group_of_site.get(chosen_site, standard)
    kept = [s for s in majority_sites if s not in demoted_sites and group_of_site.get(s, standard) == chosen_group]
    return len({site_group(s) for s in kept}) >= MIN_MAJORITY_SITES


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
    *,
    kinds: Mapping[str, EditionKind] | None = None,
    demoted: Collection[str] = (),
    file_minutes: float | None = None,
) -> list[dict[str, Any]]:
    """``nodes`` 是 (站名, cache_key) 按路由顺序, ``usable`` 是排除后的结果视图 (被排除的站为 None).

    同站多个语言节点取第一个有值的. 取值站由 ``result.field_sources`` 给出 (cache_key 折回站名).
    ``actor_identity`` (名字 → 演员库实体, 聚合已查好) 缺省时演员只按名字写法比.
    (fork) ``kinds`` (cache_key → 版次)、``demoted`` (降级的 cache_key)、``file_minutes`` (文件实测分钟) 见模块说明.
    """
    site_of = {key: site for site, key in nodes}
    group_of = {key: edition_group((kinds or {}).get(key)) for _, key in nodes}
    out: list[dict[str, Any]] = []
    for field in COMPARED_FIELDS:
        source_key = result.field_sources.get(field)
        chosen_site = site_of.get(source_key) if source_key else None
        if chosen_site is None:
            continue
        values: dict[str, Value] = {}
        key_of: dict[str, str] = {}
        for site, key in nodes:
            meta = usable.get(key)
            if meta is None or site in values:
                continue
            value = _site_value(field, meta)
            if value is not None:
                values[site] = value
                key_of[site] = key
        chosen = values.get(chosen_site)
        if chosen is None:
            continue
        if field is MetadataField.RUNTIME and runtime_matches_file(chosen, file_minutes):
            continue
        if field in PRODUCT_LEVEL:
            chosen_group = group_of.get(source_key or "", edition_group(None))
            values = {
                site: value
                for site, value in values.items()
                if site == chosen_site or (key_of[site] not in demoted and group_of[key_of[site]] == chosen_group)
            }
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
