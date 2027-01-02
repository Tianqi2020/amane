"""(fork) 这次什么图也没取到时, 哪些图片字段保持库里现值; 已经被换成占位图网址的换回哪张.

现用的图可能是兜底回合补来的 (CLO-292). 之后别的原因触发图片重做、兜底回合又失败或没跑, 物化结果是空的 (或只剩没下到的网址),
照写就把原本对的图清掉了. 这里只挑出「新结果一张没拿到、现用那张仍然站得住」的字段; 拿到了新图的字段照常换.
来源把地址换成占位图 (Q573) 也算一张没拿到: 快照里从此不列旧地址, 现用那张照样保留.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.barred import barred_urls
from ..aggregate.media_urls import image_matches, trailer_matches
from ..enums import DownloadableResource, MetadataField
from ..media.cover_orient import (
    Orientation,
    cached_sizes,
    is_promo_banner,
    is_small_portrait,
    orientation_of,
    placeholder_urls,
)
from ..media.duga_cover import duga_covers
from ..media.image_upkeep import known_numbers
from ..media.resource_store import internal_url_hash

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..lineage.store import LineageStore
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


async def _placeholders_only(
    store: ResourceStore,
    value: Sequence[str] | Mapping[str, Sequence[str]] | None,
    raw: Mapping[str, Any],
    keys: tuple[str, ...],
) -> list[str]:
    """这次给这个字段的地址除占位图外没有一张本机有图时, 返回其中的占位图网址; 否则返回空. 下不到的真图不算「有图」, 不然
    它会让占位图顶掉现用好图. ``value`` 为空时 (看网址认出的占位图不进候选) 看快照列的那些."""
    groups = value.values() if isinstance(value, Mapping) else [value or []]
    urls = [url for group in groups for url in group]
    if not urls:
        urls = [u for snap in raw.values() if isinstance(snap, Mapping) for key in keys for u in snap.get(key) or ()]
    placeholders: list[str] = []
    for url in urls:
        if await store.is_placeholder_address(url):
            placeholders.append(url)
        elif await _have(store, url) is not None:
            return []
    return placeholders


async def _stands(store: ResourceStore, field: MetadataField, url: str) -> bool:
    """这张现在能当这个字段的图: 本机有文件、不是占位图或拒收; 封套另要不是小竖图 / 宣传横幅."""
    source = await _have(store, url)
    if source is None or await placeholder_urls(store, [source]) or store.not_adopted(source):
        return False
    if field is MetadataField.THUMB_URLS:
        size = (await cached_sizes(store, [url]))[url]
        return not (is_small_portrait(size) or is_promo_banner(url, size))  # 大竖图可以是兜底封套
    return True


async def _portrait_over_wide(store: ResourceStore, fresh: str | None, current: str) -> bool:
    """``fresh`` 是竖图而 ``current`` 是缓存里读得出的非竖图."""
    if fresh is None:
        return False
    sizes = await cached_sizes(store, [fresh, current])
    return orientation_of(sizes.get(fresh)) is Orientation.PORTRAIT and orientation_of(sizes.get(current)) not in (
        None,
        Orientation.PORTRAIT,
    )


async def restored_images(
    store: ResourceStore,
    lineage: LineageStore | None,
    prior: Metadata,
    raw: Mapping[str, Any],
    new: Mapping[MetadataField, Sequence[str]],
    kinds: Collection[DownloadableResource],
) -> dict[MetadataField, list[str]]:
    """(Q573) 库里现用的封面 / 海报网址已经是占位图、这次又给不出别的图时, 换回紧挨在占位图之前的那一个首选网址.
    只认这一个 (更早的可能是因身份不对或规则改动撤下的), 它还要本机有图、没被排除的站独占、编号对得上本片; 否则不换."""
    out: dict[MetadataField, list[str]] = {}
    if lineage is None:
        return out
    for field, value in new.items():
        kind, keys = _FIELDS[field]
        current = _first(getattr(prior, str(field)))
        if kind not in kinds or current is None or not await store.is_placeholder_address(current):
            continue
        if not await _placeholders_only(store, value, raw, keys):
            continue
        conn = await lineage.connection()
        async with conn.execute(
            "SELECT value FROM field_values WHERE number = ? AND variant = ? AND field = ? AND item_index = 0 "
            "ORDER BY id DESC",
            (prior.number, prior.variant or "", str(field)),
        ) as cursor:
            earlier = [json.loads(row[0]) for row in await cursor.fetchall() if row[0]]
        for url in earlier:
            if not isinstance(url, str) or await store.is_placeholder_address(url):
                continue
            if (
                url not in barred_urls(raw)
                and image_matches(url, known_numbers(prior, raw, images_too=False))
                and await _stands(store, field, url)
            ):
                out[field] = [url]
            break
    return out


async def fields_left_without_images(
    store: ResourceStore,
    prior: Metadata,
    raw: Mapping[str, Any],
    new: Mapping[MetadataField, Sequence[str] | Mapping[str, Sequence[str]] | None],
    kinds: Collection[DownloadableResource],
) -> set[MetadataField]:
    """``new`` 是这次要写的图片字段, ``raw`` 是库里与这次合起来的快照. 返回应保持库里现值的字段.

    现用那张要仍然站得住 (``_stands``); 是远端网址的还要有快照仍在列它 (规则改了、重新解析后不再给的地址不留),
    来源换成占位图的除外: 这次除占位图外给不出一张有图的, 且占位图里有库里这个字段原来没列过的 (原来就并列着的占位图不说明地址换过,
    那是规则改了、重新解析后不再给现用那张). 预告片另要编号对得上本片: 聚合丢掉的别片预告不因快照还列着而留下.
    """
    kept: set[MetadataField] = set()
    for field, value in new.items():
        kind, keys = _FIELDS[field]
        current = _first(getattr(prior, str(field) if field is not MetadataField.EXTRAFANART else "extrafanart_urls"))
        if kind not in kinds or current is None:
            continue
        fresh = _first(value)
        if fresh == current:
            continue
        # (fork) 新结果只是兜底竖图而现用是横版封套: 不算拿到了图, 横版还站得住就保持
        downgrade = field is MetadataField.THUMB_URLS and await _portrait_over_wide(store, fresh, current)
        # 只带占位标记、本机却有文件的新地址也不算拿到了图
        if (
            not downgrade
            and fresh is not None
            and not await store.is_placeholder_address(fresh)
            and await _have(store, fresh) is not None
        ):
            continue
        if not await _stands(store, field, current):
            continue
        if field is MetadataField.TRAILER_URLS and not trailer_matches(current, known_numbers(prior, raw)):
            continue
        wanted = (*keys, "extrafanart", "verified_stills") if downgrade else keys  # 借来的封套列在剧照里
        if (
            internal_url_hash(current) is None
            and not _listed(raw, wanted, current)
            and not (downgrade and current in duga_covers(raw))
        ):
            listed_before = getattr(prior, str(field) if field is not MetadataField.EXTRAFANART else "extrafanart_urls")
            swapped = await _placeholders_only(store, value, raw, keys)
            if isinstance(listed_before, Mapping):
                listed_before = [url for group in listed_before.values() for url in group]
            if not set(swapped) - set(listed_before or []):
                continue
        kept.add(field)
    return kept
