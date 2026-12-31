"""(fork) 这次什么图也没取到时, 哪些图片字段保持库里现值.

现用的图可能是兜底回合补来的 (CLO-292). 之后别的原因触发图片重做、兜底回合又失败或没跑, 物化结果是空的 (或只剩没下到的网址),
照写就把原本对的图清掉了. 这里只挑出「新结果一张没拿到、现用那张仍然站得住」的字段; 拿到了新图的字段照常换.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..enums import DownloadableResource, MetadataField
from ..media.cover_orient import Orientation, cached_sizes, is_promo_banner, orientation_of, placeholder_urls
from ..media.resource_store import internal_url_hash

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..media import ResourceStore

# 字段 -> (下载类型, 快照里哪些键给得出这个字段的地址)
_FIELDS: dict[MetadataField, tuple[DownloadableResource, tuple[str, ...]]] = {
    MetadataField.POSTER_URLS: (DownloadableResource.poster, ("poster_urls", "thumb_urls")),
    MetadataField.THUMB_URLS: (DownloadableResource.thumb, ("thumb_urls",)),
    MetadataField.TRAILER_URLS: (DownloadableResource.trailer, ("trailer_urls",)),
    MetadataField.EXTRAFANART: (DownloadableResource.extrafanart, ("extrafanart",)),
}


def _first(value: Sequence[str] | Mapping[str, Sequence[str]] | None) -> str | None:
    """正在用的那张: 列表首项; 剧照是首个非空组的首项."""
    if isinstance(value, Mapping):
        return next((urls[0] for urls in value.values() if urls), None)
    return next(iter(value or []), None)


async def _have(store: ResourceStore, url: str) -> str | None:
    """本机有这张图时返回它的来源网址 (内部地址换成资源记录里的), 没有返回 ``None``."""
    if (internal := internal_url_hash(url)) is not None:
        found = await store.get_by_url_hash(internal)
        if found is None:
            return None
        url = found[0].url
    return url if await store.resolve(url) is not None else None


def _listed(raw: Mapping[str, Any], keys: tuple[str, ...], url: str) -> bool:
    return any(isinstance(snap, Mapping) and url in (snap.get(key) or ()) for snap in raw.values() for key in keys)


async def fields_left_without_images(
    store: ResourceStore,
    prior: Metadata,
    raw: Mapping[str, Any],
    new: Mapping[MetadataField, Sequence[str] | Mapping[str, Sequence[str]] | None],
    kinds: Collection[DownloadableResource],
) -> set[MetadataField]:
    """``new`` 是这次要写的图片字段, ``raw`` 是库里与这次合起来的快照. 返回应保持库里现值的字段.

    现用那张要仍然站得住: 本机有文件、没被判成占位图或拒收; 是远端网址的还要有快照仍在列它 (规则改了、重新解析后
    不再给的地址不留); 封套另要不是竖图 / 宣传横幅 (那是有意不当封套的).
    """
    kept: set[MetadataField] = set()
    for field, value in new.items():
        kind, keys = _FIELDS[field]
        current = _first(getattr(prior, str(field) if field is not MetadataField.EXTRAFANART else "extrafanart_urls"))
        if kind not in kinds or current is None:
            continue
        fresh = _first(value)
        if fresh == current or (fresh is not None and await _have(store, fresh) is not None):
            continue
        source = await _have(store, current)
        if source is None or await placeholder_urls(store, [source]) or store.not_adopted(source):
            continue
        if internal_url_hash(current) is None and not _listed(raw, keys, current):
            continue
        if field is MetadataField.THUMB_URLS:
            size = (await cached_sizes(store, [current]))[current]
            if orientation_of(size) is Orientation.PORTRAIT or is_promo_banner(current, size):
                continue
        kept.add(field)
    return kept
