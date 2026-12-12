"""特典版的标签: 聚合结果用到的权威来源选中了特典版商品时, 标签里加一个「特典版」, 方便在 Emby 里筛选.

「权威来源」指给出标题或片长的来源 (特典版的标题与片长都跟着商品走). 标签名在内置别名种子 ``data/genre_seed.json`` 里登记为固定类别
(``keep``), 类别收敛 (``handlers/genre_canon.py``) 因此原样保留它, 不翻译、不送待审.
"""

from collections.abc import Mapping

from ..crawlers.editions import EditionKind
from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
from .models import AggregatedMetadata

__all__ = ["SPECIAL_EDITION_TAG", "apply_special_edition_tag", "has_special_edition"]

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
