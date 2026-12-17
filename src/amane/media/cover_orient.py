"""封面的横竖类别与主选提前 (本 fork 新增, 见 docs/dev/lineage.md「封面横竖」).

- 类别按宽高比分三类: 竖 (< ``PORTRAIT_MAX``)、方 (``PORTRAIT_MAX`` ~ ``LANDSCAPE_MIN``)、横 (> ``LANDSCAPE_MIN``).
  封面核对 (``handlers/cover_review``) 只在同类图之间比较距离: 竖图与横图的构图不同, 比出来的距离没有意义.
- fanart 主选 (``thumb_urls[0]``) 应是横图: 拼好候选后首张是竖图, 而后面有横图, 就把第一张横图提到最前 (``lift_landscape``).
  只在已经进了候选表的图之间重排: 竖图不删、横图之间保持原来的站点顺序、比例被换掉的 (``excluded``) 不提;
  取不到尺寸的图不动. 尺寸只取资源缓存里已有的文件, 不联网 (``cached_sizes``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .images import probe_oriented_size
from .resource_store import RESOURCE_URL_PREFIX, internal_url_hash

if TYPE_CHECKING:
    from .resource_store import ResourceStore

PORTRAIT_MAX = 0.9
"""宽高比低于它的图是竖图 (封面正面约 0.7)."""
LANDSCAPE_MIN = 1.1
"""宽高比高于它的图是横图 (封套约 1.33 ~ 1.5, 16:9 约 1.78); 两者之间是方图 (如 1000x1000)."""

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


def lift_note(lift: Lift, *, source: str | None, url_hash: str) -> str:
    """第二层 steps 的留痕: ``cover_orient:lifted:<站>:<宽x高>:over:<宽x高>:<网址短哈希>``."""
    return (
        f"cover_orient:lifted:{source or '?'}:{lift.size[0]}x{lift.size[1]}"
        f":over:{lift.front_size[0]}x{lift.front_size[1]}:{url_hash}"
    )


async def cached_sizes(store: ResourceStore, urls: Sequence[str]) -> dict[str, Size | None]:
    """资源缓存里已有文件的尺寸 (EXIF 转正后); 没缓存 / 读不出的记 ``None``. 只读本地, 不联网."""
    out: dict[str, Size | None] = {}
    for url in dict.fromkeys(urls):
        path = await store.resolve(url)
        out[url] = await asyncio.to_thread(probe_oriented_size, path) if path is not None else None
    return out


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
