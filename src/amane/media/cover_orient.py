"""封面的横竖类别与主选提前 (本 fork 新增, 见 docs/dev/lineage.md「封面横竖」).

- 类别按宽高比分三类: 竖 (< ``PORTRAIT_MAX``)、方 (``PORTRAIT_MAX`` ~ ``LANDSCAPE_MIN``)、横 (> ``LANDSCAPE_MIN``).
  封面核对 (``handlers/cover_review``) 只在同类图之间比较距离: 竖图与横图的构图不同, 比出来的距离没有意义.
- fanart 主选 (``thumb_urls[0]``) 应是横图: 拼好候选后首张是竖图, 而后面有横图, 就把第一张横图提到最前 (``lift_landscape``).
  只在已经进了候选表的图之间重排: 竖图不删、横图之间保持原来的站点顺序、比例被换掉的 (``excluded``) 不提;
  取不到尺寸的图不动. 尺寸只取资源缓存里已有的文件, 不联网 (``cached_sizes``).
- 竖图一律不当封套 (``arrange_cover``): 有横图就用横图 (降级站 / 比例被换掉 / 带水印的只在没有别的横图时才用);
  一张横图都没有时竖图从封套候选里去掉 (方图与取不到尺寸的照旧留着), 改当海报: 取最大的一张,
  长边不到 ``PORTRAIT_MIN_LONG_SIDE`` 的不用.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .images import probe_oriented_size
from .resource_store import META_PLACEHOLDER, RESOURCE_URL_PREFIX, internal_url_hash

if TYPE_CHECKING:
    from .resource_store import ResourceStore

PORTRAIT_MAX = 0.9
"""宽高比低于它的图是竖图 (封面正面约 0.7)."""
LANDSCAPE_MIN = 1.1
"""宽高比高于它的图是横图 (封套约 1.33 ~ 1.5, 16:9 约 1.78); 两者之间是方图 (如 1000x1000)."""

PORTRAIT_MIN_LONG_SIDE = 800
"""(fork) 长边不到这么多像素的竖图不当封面也不当封套. 是本 fork 定的门槛, 取自现有检查脚本「封面图宽度不到 800 像素」的口径."""

Size = tuple[int, int]


class Orientation(StrEnum):
    PORTRAIT = "portrait"
    SQUARE = "square"
    LANDSCAPE = "landscape"


def orientation_of(size: Size | None) -> Orientation | None:
    """宽高比定类别; 尺寸未知或非正返回 ``None``."""
    if size is None or size[0] <= 0 or size[1] <= 0:
        return None
    ratio = size[0] / size[1]
    if ratio < PORTRAIT_MAX:
        return Orientation.PORTRAIT
    if ratio > LANDSCAPE_MIN:
        return Orientation.LANDSCAPE
    return Orientation.SQUARE


def comparable(a: Size | None, b: Size | None) -> bool:
    """两张图是同一类别 (任一尺寸未知时不算同类)."""
    first, second = orientation_of(a), orientation_of(b)
    return first is not None and first is second


@dataclass(frozen=True)
class Lift:
    """一次主选提前: 把 ``url`` (原第 ``index`` 张) 提到最前, 代替首张竖图 ``front``."""

    url: str
    front: str
    index: int
    size: Size
    front_size: Size


def find_lift(urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str] = ()) -> Lift | None:
    """首张是竖图且后面有横图时返回要提前的那张 (第一张横图); 无需调整 / 拿不到首张尺寸 / 没有可提的返回 ``None``."""
    if len(urls) < 2:
        return None
    front = urls[0]
    front_size = sizes.get(front)
    if orientation_of(front_size) is not Orientation.PORTRAIT or front_size is None:
        return None
    for index, url in enumerate(urls[1:], start=1):
        size = sizes.get(url)
        if url in excluded or size is None:
            continue
        if orientation_of(size) is Orientation.LANDSCAPE:
            return Lift(url=url, front=front, index=index, size=size, front_size=front_size)
    return None


def lift_landscape(
    urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str] = ()
) -> tuple[list[str], Lift | None]:
    """按 ``find_lift`` 重排: 提前的那张放首位, 其余保持原来的相对顺序; 不需要调整时原样返回."""
    lift = find_lift(urls, sizes, excluded)
    if lift is None:
        return list(urls), None
    return [lift.url, *(u for u in urls if u != lift.url)], lift


def is_small_portrait(size: Size | None) -> bool:
    return orientation_of(size) is Orientation.PORTRAIT and size is not None and max(size) < PORTRAIT_MIN_LONG_SIDE


def pick_portrait(urls: Sequence[str], sizes: Mapping[str, Size | None], barred: Collection[str] = ()) -> str | None:
    """够大的竖图里像素最多的那张 (一样大取靠前的); ``barred`` 里的只在没有别的可选时才用; 没有够大的返回 ``None``."""
    usable = [
        (u, size)
        for u in dict.fromkeys(urls)
        if (size := sizes.get(u)) is not None
        and orientation_of(size) is Orientation.PORTRAIT
        and not is_small_portrait(size)
    ]
    pool = [item for item in usable if item[0] not in barred] or usable
    return max(pool, key=lambda item: item[1][0] * item[1][1])[0] if pool else None


@dataclass(frozen=True)
class CoverArrangement:
    """``arrange_cover`` 的结果."""

    thumbs: list[str]
    lift: Lift | None
    posters: list[str] | None
    """``None`` 表示海报不动 (只有整部片一张横图都没有时才重排)."""
    no_cover: bool
    """竖图去掉之后没有任何横图 / 方图可当封套."""


def arrange_cover(
    thumbs: Sequence[str],
    posters: Sequence[str],
    sizes: Mapping[str, Size | None],
    *,
    thumb_barred: Collection[str] = (),
    poster_barred: Collection[str] = (),
    placeholders: Collection[str] = (),
) -> CoverArrangement:
    """首张封套候选是竖图时的重排; 首张不是竖图时原样返回.

    有横图: 提到最前, 先提不在 ``thumb_barred`` 里的, 没有才提里面的. 没有横图: 竖图退出封套候选,
    海报取封套与海报候选里最大的竖图 (``pick_portrait``), 其余海报候选里的小竖图去掉.
    ``placeholders`` (下到过、认出是占位图的, ``placeholder_urls``) 这时也退出封套候选: 它们不是封套, 留着会被当封套显示."""
    lifted, lift = lift_landscape(thumbs, sizes, thumb_barred)
    if lift is None:
        lifted, lift = lift_landscape(thumbs, sizes)
    if lift is not None or not thumbs or orientation_of(sizes.get(thumbs[0])) is not Orientation.PORTRAIT:
        return CoverArrangement(lifted, lift, None, False)
    portraits = [u for u in thumbs if orientation_of(sizes.get(u)) is Orientation.PORTRAIT]
    rest = [u for u in thumbs if u not in portraits and u not in placeholders]
    best = pick_portrait([*posters, *portraits], sizes, poster_barred)
    kept = [u for u in posters if u != best and not is_small_portrait(sizes.get(u))]
    no_cover = not any(orientation_of(sizes.get(u)) is not None for u in rest)
    return CoverArrangement(rest, None, [best, *kept] if best else kept, no_cover)


def lift_note(lift: Lift, *, source: str | None, url_hash: str) -> str:
    """第二层 steps 的留痕: ``cover_orient:lifted:<站>:<宽x高>:over:<宽x高>:<网址短哈希>``."""
    return (
        f"cover_orient:lifted:{source or '?'}:{lift.size[0]}x{lift.size[1]}"
        f":over:{lift.front_size[0]}x{lift.front_size[1]}:{url_hash}"
    )


async def cached_sizes(store: ResourceStore, urls: Sequence[str]) -> dict[str, Size | None]:
    """资源缓存里已有文件的尺寸 (EXIF 转正后, 超分之前); 没缓存 / 读不出的记 ``None``. 只读本地, 不联网."""
    out: dict[str, Size | None] = {}
    for url in dict.fromkeys(urls):
        path = await store.resolve(url)
        size = await asyncio.to_thread(probe_oriented_size, path) if path is not None else None
        if size is not None and (record := await store.get_by_url(url)) is not None:
            size = _before_upscale(record.meta, size)
        out[url] = size
    return out


async def placeholder_urls(store: ResourceStore, urls: Sequence[str]) -> set[str]:
    """资源缓存里打了占位图标记的网址."""
    out: set[str] = set()
    for url in dict.fromkeys(urls):
        record = await store.get_by_url(url)
        if record is not None and isinstance((record.meta or {}).get(META_PLACEHOLDER), dict):
            out.add(url)
    return out


def _before_upscale(meta: object, size: Size) -> Size:
    """早先超分是就地覆盖的 (``meta.sr`` 只记倍率): 按倍率除回, 免得放大过的小图过了门槛."""
    sr = meta.get("sr") if isinstance(meta, dict) else None
    if not isinstance(sr, dict) or "file" in sr or not isinstance(scale := sr.get("scale"), int) or scale <= 0:
        return size
    return size[0] // scale, size[1] // scale


async def poster_crop_origin(store: ResourceStore, poster_urls: Sequence[str]) -> str | None:
    """当前海报是裁出来的就返回它的裁切来源图网址 (资源 meta 的 ``src``); 远程图 / 查不到 / 不是裁的返回 ``None``.

    自动裁的海报在 ``poster_urls`` 里存内部地址 ``/api/resources/<hash>`` (资源表里的 url 是 ``derived:…``), 先按 hash 解析再读 meta."""
    if not poster_urls:
        return None
    url = poster_urls[0]
    if (token := internal_url_hash(url)) is not None:
        found = await store.get_by_url_hash(token)
        record = found[0] if found is not None else None
    else:
        record = await store.get_by_url(url)
    meta = record.meta if record is not None else None
    if (
        isinstance(meta, dict)
        and meta.get("op") == "crop"
        and isinstance(src := meta.get("src"), str)
        and src.startswith(("http://", "https://", f"{RESOURCE_URL_PREFIX}/"))  # derived:… 之类前端加载不了的不算
    ):
        return src
    return None


async def crop_source(store: ResourceStore, poster_urls: Sequence[str], thumb_urls: Sequence[str]) -> str | None:
    """手动裁海报该从哪张图裁: 当前海报的裁切来源 (``poster_crop_origin``) → 第一张竖图 → ``thumb_urls[0]``.

    fanart 主选提前成横图之后, ``thumb_urls[0]`` 不再是自动海报的裁切来源 (那是竖的正面图); 竖图判断只读缓存, 不联网."""
    if (origin := await poster_crop_origin(store, poster_urls)) is not None:
        return origin
    sizes = await cached_sizes(store, thumb_urls)
    for url in thumb_urls:
        if orientation_of(sizes.get(url)) is Orientation.PORTRAIT:
            return url
    return thumb_urls[0] if thumb_urls else None
