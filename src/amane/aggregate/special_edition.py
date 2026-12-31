"""特典版的标签: 聚合结果用到的权威来源选中了特典版商品时, 标签里加一个「特典版」, 方便在 Emby 里筛选.

「权威来源」指给出标题或片长的来源 (特典版的标题与片长都跟着商品走). 标签名在内置别名种子 ``data/genre_seed.json`` 里登记为固定类别
(``keep``), 类别收敛 (``handlers/genre_canon.py``) 因此原样保留它, 不翻译、不送待审.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..crawlers.editions import EditionBasis, EditionKind, source_edition, special_marker
from ..crawlers.models import FileDuration, MediaMetadata, SearchQuery
from ..crawlers.series_kinds import LONG_RUNTIME_MINS, has_compilation_keyword
from ..enums import MetadataField
from ..observability import current
from .edition_decision import special_by_deluxe_title_only
from .identity import WitnessDecision
from .models import AggregatedMetadata, AggregateResult
from .rescue import is_rescue_snapshot
from .stale import IDENTITY_MARK

__all__ = [
    "COMPILATION_TAG",
    "FILE_MEASURED_SOURCE",
    "SPECIAL_EDITION_TAG",
    "SPECIAL_EDITION_VARIANT_TAGS",
    "UnfoundSpecial",
    "apply_special_edition_tag",
    "apply_unfound_special_edition",
    "has_special_edition",
    "unfound_special_edition",
]

SPECIAL_EDITION_TAG = "特典版"
SPECIAL_EDITION_VARIANT_TAGS: dict[str, str] = {"mgs": "特典版·MGS", "dmm": "特典版·DMM"}
"""特典版的来源种类 (写在「特典版」之外, 方便按种类筛选): MGS 独有的特典 (标题带「MGSだけのおまけ映像付き」之类, 同番号) 与 DMM 的特典版
(DMM / r18dev 的特典商品, 一般是另外的番号或后缀 v / ex / sp). 来源认的是给出标题 / 片长的那个站; 别的站 (片商官网、第三方) 只加「特典版」."""
COMPILATION_TAG = "合集"
"""合集 / 总集编: 标题有合集关键词、且片长 4 小时以上 (两条互相独立的证据, 与系列清单的作品种类判定同口径); 只有其一不加."""
_MGS_SITES = frozenset({"mgstage", "wayback_mgstage"})
_ARCHIVE_OF = {"wayback_mgstage": "mgstage", "wayback_dmm": "dmm", "wayback_official": "official"}
_DMM_SITES = frozenset({"dmm", "r18dev", "wayback_dmm"})


def special_edition_variant(
    result: AggregatedMetadata,
    kinds: Mapping[str, EditionKind] | None = None,
    demoted: Collection[str] = (),
) -> str | None:
    """特典版的来源种类 (``mgs`` / ``dmm``), 认不出 (片商官网等别的站) 返回 ``None``: 取标题或片长的来源站决定.

    (fork) 有来源被 ``kinds`` 判为特典版时看它的站: 标题取普通版、片长取特典版时不记成普通版那一站的种类 (Q410 G04b-11)."""
    sources = [result.field_sources.get(field) for field in (MetadataField.TITLE, MetadataField.RUNTIME)]
    special = [s for s in sources if s is not None and kinds is not None and kinds.get(s) is EditionKind.SPECIAL]
    for source in [*special, *sources]:
        if source is None or source in demoted:
            continue
        site = source.split(":", 1)[0]
        if site in _MGS_SITES:
            return "mgs"
        if site in _DMM_SITES:
            return "dmm"
    return None


def is_compilation(title: str | None, runtime: int | None) -> bool:
    """标题有合集关键词、且片长 4 小时以上 (两条独立证据); 带 リマスター / ノーカット 的不算 (同 ``series_kinds``)."""
    if not title or runtime is None or runtime < LONG_RUNTIME_MINS:
        return False
    return has_compilation_keyword(title)


def has_special_edition(
    result: AggregatedMetadata,
    fetched: Mapping[str, MediaMetadata | None],
    excluded_sites: Collection[str] = (),
    kinds: Mapping[str, EditionKind] | None = None,
    demoted: Collection[str] = (),
) -> bool:
    """标题或片长的取值来源选中的是特典版商品 (来源站名去掉语言后缀后在 ``excluded_sites`` 里的不算).

    (fork) ``kinds`` 是引擎按标题标记 / 商品编号后缀 / 片长给每个快照判的版次 (``edition_decision``): 取值来源的快照被判为
    特典版就算, 不限于 DMM / r18dev 自己标的版次. ``excluded_sites`` 是用户设的 ``field_blacklist[tags]``, 两种判法都不算;
    不拿编译好的标签字段链判: 存档兜底站 (wayback_mgstage 等) 本来就不在链上 (清单 A-30, Q410 G04b-11).
    """
    for field in (MetadataField.TITLE, MetadataField.RUNTIME):
        source = result.field_sources.get(field)
        if source is not None and source in demoted:
            # 降级站 (版次与文件不同 / 另一件商品) 只是别的站都没值时的兜底: 它是特典版不说明文件是特典版
            continue
        if source is not None:
            site = source.split(":", 1)[0]
            # (fork) 网页存档里的旧页与原站是同一份数据: 用户剔掉原站时一起剔
            if site in excluded_sites or _ARCHIVE_OF.get(site) in excluded_sites:
                continue
        if source is not None and kinds is not None and kinds.get(source) is EditionKind.SPECIAL:
            if special_by_deluxe_title_only(source, {k: d for k, d in fetched.items() if d is not None}):
                continue
            return True
        snapshot = fetched.get(source) if source is not None else None
        own = source_edition(snapshot.edition) if snapshot is not None else None
        if own is not None and own.kind is EditionKind.SPECIAL:
            return True
    return False


def apply_special_edition_tag(
    result: AggregatedMetadata,
    fetched: Mapping[str, MediaMetadata | None],
    *,
    allowed_sites: Collection[str] | None = None,
    excluded_sites: Collection[str] = (),
    kinds: Mapping[str, EditionKind] | None = None,
    demoted: Collection[str] = (),
) -> bool:
    """需要时把「特典版」追加到标签末尾 (已有则不重复); 返回是否追加.

    ``allowed_sites`` 是标签字段链上的站, 只管合集标签; 特典版标签只受 ``excluded_sites`` (用户设的 ``field_blacklist[tags]``) 约束.
    """
    changed = False
    allowed = allowed_sites is None or any(site in allowed_sites for site in _tag_sites(result))
    if allowed and is_compilation(result.title, result.runtime) and COMPILATION_TAG not in result.tags:
        result.tags = [*result.tags, COMPILATION_TAG]
        changed = True
    if has_special_edition(result, fetched, excluded_sites, kinds, demoted):
        extra = [SPECIAL_EDITION_TAG]
        variant = special_edition_variant(result, kinds, demoted)
        if variant is not None:
            extra.append(SPECIAL_EDITION_VARIANT_TAGS[variant])
        add = [tag for tag in extra if tag not in result.tags]
        if add:
            result.tags = [*result.tags, *add]
            changed = True
    return changed


def _tag_sites(result: AggregatedMetadata) -> list[str]:
    """标题 / 片长的取值来源站名 (去掉语言后缀); 合集标签与特典版标签一样受标签字段链约束."""
    return [
        source.split(":", 1)[0]
        for field in (MetadataField.TITLE, MetadataField.RUNTIME)
        if (source := result.field_sources.get(field)) is not None
    ]


FILE_MEASURED_SOURCE = "file_measured"
"""``field_sources`` 里片长取自文件实测的记法 (与 ``manual`` / ``local_nfo`` 一样不是站点键)."""
_NFO_SOURCE = "local_nfo"


@dataclass(frozen=True)
class UnfoundSpecial:
    """文件像是特典版, 但没有任何来源给出与文件吻合的特典版商品: 片长改写文件实测分钟数 (不进「片长不符」待审)."""

    minutes: int
    basis: EditionBasis
    evidence: str
    """命中的标记 / 商品编号, 写进日志."""


def _used_special(field_sources: Mapping[str, str], raw: Mapping[str, Mapping[str, Any]]) -> bool:
    for field in (MetadataField.TITLE, MetadataField.RUNTIME):
        edition = (raw.get(field_sources.get(field) or "") or {}).get("edition")
        if isinstance(edition, Mapping) and edition.get("kind") == EditionKind.SPECIAL:
            return True
    return False


def _usable_snapshots(result: AggregateResult) -> list[Mapping[str, Any]]:
    """可作证据的来源快照: 不含旧 NFO、兜底来源 (``rescue``) 与带身份标记 (降级 / 存疑 / 放行) 的快照."""
    return [
        snapshot
        for key, snapshot in result.raw.items()
        if key.split(":", 1)[0] != _NFO_SOURCE
        and IDENTITY_MARK not in snapshot
        and not is_rescue_snapshot(key, snapshot)
    ]


def unfound_special_edition(
    result: AggregateResult,
    file_duration: FileDuration | None,
    *,
    file_name: str | None,
) -> UnfoundSpecial | None:
    """文件比标称片长长 (超出容差), 且有特典版证据、而没有来源给出吻合的特典版商品时, 返回改写后的片长; 否则 ``None`` (照旧进「片长不符」待审).

    证据二选一: 文件名里的特典标记, 来源记下了镜像里
    这部片确有特典版商品 (``edition_candidates``; 只认标称片长为空或与文件吻合的, 片长对不上的特典版不是这个文件). 证据只看正常的来源快照:
    身份存疑的 (``held_sources`` 非空, 或文件证据没有定论) 不改, 带降级 / 存疑标记的快照与兜底来源的快照不作证据.
    只是更长、没有任何证据的不改.
    """
    runtime = result.metadata.runtime
    if file_duration is None or runtime is None or runtime <= 0 or file_duration.matches(runtime) is not False:
        return None
    if file_duration.seconds <= runtime * 60 or _used_special(result.field_sources, result.raw):
        return None
    if result.held_sources or (result.witness or {}).get("decision") == WitnessDecision.HELD:
        return None
    minutes = round(file_duration.seconds / 60)
    if (marker := special_marker(Path(file_name).name if file_name else None)) is not None:
        return UnfoundSpecial(minutes, EditionBasis.FILENAME_MARKER, marker)
    for snapshot in _usable_snapshots(result):
        for candidate in snapshot.get("edition_candidates") or []:
            if (
                isinstance(candidate, Mapping)
                and candidate.get("kind") == EditionKind.SPECIAL
                and file_duration.matches(candidate.get("runtime")) is not False
            ):
                return UnfoundSpecial(minutes, EditionBasis.MIRROR_SIBLING, str(candidate.get("product_id")))
    return None


def apply_unfound_special_edition(
    result: AggregateResult,
    query: SearchQuery,
    file_name: str | None,
    number: str,
) -> UnfoundSpecial | None:
    """找不到商品的特典版: 把片长改写成文件实测分钟数, 来源记 ``file_measured``, 依据写进 ``field_notes`` (判定见 ``unfound_special_edition``).

    ``file_name`` 是文件路径 (绑定的文件优先). 旧 NFO 的标题 / 商品链接不是证据 (用户 12-19 定). 返回判定结果, 没有改动返回 ``None``.
    """
    found = unfound_special_edition(
        result,
        query.file_duration,
        file_name=file_name,
    )
    if found is None:
        return None
    field_name = str(MetadataField.RUNTIME)
    result.metadata.runtime = found.minutes
    result.metadata.field_sources[field_name] = FILE_MEASURED_SOURCE
    result.field_sources[field_name] = FILE_MEASURED_SOURCE
    result.field_notes[field_name] = [f"{FILE_MEASURED_SOURCE}:{found.basis}"]
    current().warning(
        "special edition not found in any source, runtime taken from the file",
        number=number,
        runtime=found.minutes,
        basis=str(found.basis),
        evidence=found.evidence,
    )
    return found
