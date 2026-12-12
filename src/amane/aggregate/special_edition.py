"""特典版的标签: 聚合结果用到的权威来源选中了特典版商品时, 标签里加一个「特典版」, 方便在 Emby 里筛选.

「权威来源」指给出标题或片长的来源 (特典版的标题与片长都跟着商品走). 标签名在内置别名种子 ``data/genre_seed.json`` 里登记为固定类别
(``keep``), 类别收敛 (``handlers/genre_canon.py``) 因此原样保留它, 不翻译、不送待审.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..crawlers.editions import EditionBasis, EditionKind, has_special_suffix, special_marker
from ..crawlers.models import FileDuration, MediaMetadata
from ..enums import MetadataField
from .models import AggregatedMetadata, AggregateResult

__all__ = [
    "FILE_MEASURED_SOURCE",
    "SPECIAL_EDITION_TAG",
    "UnfoundSpecial",
    "apply_special_edition_tag",
    "has_special_edition",
    "unfound_special_edition",
]

SPECIAL_EDITION_TAG = "特典版"


def has_special_edition(result: AggregatedMetadata, fetched: Mapping[str, MediaMetadata | None]) -> bool:
    """标题或片长的取值来源选中的是特典版商品."""
    for field in (MetadataField.TITLE, MetadataField.RUNTIME):
        source = result.field_sources.get(field)
        snapshot = fetched.get(source) if source is not None else None
        if snapshot is not None and snapshot.edition is not None and snapshot.edition.kind is EditionKind.SPECIAL:
            return True
    return False


def apply_special_edition_tag(result: AggregatedMetadata, fetched: Mapping[str, MediaMetadata | None]) -> bool:
    """需要时把「特典版」追加到标签末尾 (已有则不重复); 返回是否追加."""
    if SPECIAL_EDITION_TAG in result.tags or not has_special_edition(result, fetched):
        return False
    result.tags = [*result.tags, SPECIAL_EDITION_TAG]
    return True


FILE_MEASURED_SOURCE = "file_measured"
"""``field_sources`` 里片长取自文件实测的记法 (与 ``manual`` / ``local_nfo`` 一样不是站点键)."""
_NFO_SOURCE = "local_nfo"
_CID = re.compile(r"(?:cid|id)=([a-z0-9_]+)", re.IGNORECASE)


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


def unfound_special_edition(
    result: AggregateResult,
    file_duration: FileDuration | None,
    *,
    file_name: str | None,
    nfo_title: str | None,
    nfo_source_url: str | None,
) -> UnfoundSpecial | None:
    """文件比标称片长长 (超出容差), 且有特典版证据、而没有来源给出吻合的特典版商品时, 返回改写后的片长; 否则 ``None`` (照旧进「片长不符」待审).

    证据三选一: 文件名里的特典标记, 旧 NFO 的标题带特典标记或 ``source_url`` 的商品编号带 ``v`` / ``ex`` / ``sp`` 后缀, 来源记下了镜像里
    这部片确有特典版商品 (``edition_candidates``). 只是更长、没有任何证据的 (可能是别的片) 不改.
    """
    runtime = result.metadata.runtime
    if file_duration is None or runtime is None or runtime <= 0 or file_duration.matches(runtime) is not False:
        return None
    if file_duration.seconds <= runtime * 60 or _used_special(result.field_sources, result.raw):
        return None
    minutes = round(file_duration.seconds / 60)
    if (marker := special_marker(Path(file_name).name if file_name else None)) is not None:
        return UnfoundSpecial(minutes, EditionBasis.FILENAME_MARKER, marker)
    if (marker := special_marker(nfo_title)) is not None:
        return UnfoundSpecial(minutes, EditionBasis.LEGACY_NFO_CID, marker)
    cid = _CID.search(nfo_source_url or "")
    if cid is not None and has_special_suffix(cid.group(1)):
        return UnfoundSpecial(minutes, EditionBasis.LEGACY_NFO_CID, cid.group(1))
    for key, snapshot in result.raw.items():
        if key.split(":", 1)[0] == _NFO_SOURCE:
            continue
        for candidate in snapshot.get("edition_candidates") or []:
            if isinstance(candidate, Mapping) and candidate.get("kind") == EditionKind.SPECIAL:
                return UnfoundSpecial(minutes, EditionBasis.MIRROR_SIBLING, str(candidate.get("product_id")))
    return None
