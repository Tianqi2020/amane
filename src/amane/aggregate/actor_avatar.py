"""(fork) 选头像 (演员刮削在写库前调用; 离线重算同样走这里, 只量本地已有的文件).

- gfriends 只凭名字找图. 查到图的那个名字是通用名 (只有名没有姓、罗马字、库里另有别人叫这个名字) 时, 要有别的资料页写了这个名字、
  且页面作品与库里她的影片对得上才用; 同一张图另一位演员也在用、而他是凭全名查到的, 通用名这一方不用.
  两份档案互相写着对方的名字 (多半是同一人, 归演员合并) 不算「别人」.
- gfriends 的索引把一个人的各个名字指到同一个图片文件: 实际给的文件名是库里另一位演员的展示名时, 这张图是那一位的 (见 ``gfriends_file_name``).
- 占位图网址、横图 (场景图) 不当头像; 短边太小的排在最后, 只在没有别的时候用.
- xslist 的头像在质询后面, 取它要过盾: 只在别的站已下到的头像里没有长边够 ``XSLIST_BELOW_LONG_SIDE`` 的时候才取;
  取到且比别的都大才排到最前, 否则排在别的站后面.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from ..crawlers.actor.film_numbers import expand_listed_numbers
from ..media.images import probe_oriented_size
from ..media.placeholders import is_placeholder_url
from ..utils.name_key import match_key
from .name_strength import is_generic_name, is_given_only

if TYPE_CHECKING:
    from pathlib import Path

    from ..media.resource_store import ResourceStore

__all__ = [
    "MIN_SHORT_SIDE",
    "XSLIST_BELOW_LONG_SIDE",
    "ImageHolder",
    "NamedPage",
    "bad_avatar",
    "gfriends_file_name",
    "gfriends_usable",
    "is_xslist_image",
    "order_avatars",
    "prune_xslist",
    "xslist_wanted",
]

MIN_SHORT_SIDE = 120
"""短边不到这么多像素的头像只在没有别的时候用."""
MAX_WIDTH_RATIO = 1.2
"""宽超过高这么多倍算横图 (场景图 / 横幅)."""
XSLIST_BELOW_LONG_SIDE = 400
"""别的站已下到的头像最好的一张长边不到这么多像素 (或一张都没有) 才取 xslist 的. 取自 gfriends 图的常见尺寸 (400x400)."""


@dataclass(frozen=True)
class NamedPage:
    """一个资料页: 页面写的名字与作品番号."""

    names: Sequence[str]
    film_numbers: Sequence[str]


@dataclass(frozen=True)
class ImageHolder:
    """另一位也在用这张图的演员; ``matched`` 是他的 gfriends 快照里查图用的名字."""

    name: str
    aliases: Sequence[str]
    matched: str


def _keys(names: Iterable[str]) -> set[str]:
    return {key for name in names if name and (key := match_key(name))}


_FILE_VARIANT = re.compile(r"^AI-Fix-|[-_ ]*[(（]?\d+[)）]?$")


def gfriends_file_name(path_or_url: str) -> str:
    """gfriends 实际给的图片文件名写的名字 (去掉扩展名、``AI-Fix-`` 前缀与序号)."""
    stem = unquote(path_or_url).split("?", 1)[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return _FILE_VARIANT.sub("", stem).strip()


def _number_key(number: str) -> str:
    return number.strip().upper()


def _plain_name(name: str) -> bool:
    return is_given_only(name) or is_generic_name(name)


def gfriends_usable(
    matched: str,
    *,
    actor_names: Sequence[str],
    pages: Sequence[NamedPage],
    library_numbers: Collection[str],
    same_named: Sequence[tuple[str, Sequence[str]]] = (),
    holders: Sequence[ImageHolder] = (),
) -> bool:
    """按 ``matched`` 这个名字查到的 gfriends 图能不能给这位演员用.

    ``actor_names``: 她的展示名与别名; ``pages``: 通过身份核对的其它资料页; ``same_named``: 库里其它叫 ``matched``
    的演员 ``(展示名, 别名)``; ``holders``: 其它在用同一张图的演员.
    """
    mine = _keys(actor_names)

    def same_person(name: str, aliases: Sequence[str]) -> bool:
        return match_key(name) in mine or (bool(actor_names) and match_key(actor_names[0]) in _keys(aliases))

    others = [name for name, aliases in same_named if not same_person(name, aliases)]
    if not _plain_name(matched) and not others:
        return True
    if any(
        not same_person(holder.name, holder.aliases) and holder.matched and not _plain_name(holder.matched)
        for holder in holders
    ):
        return False
    if not any(page.film_numbers for page in pages):
        return True  # 没有任何资料页列作品: 无从对作品, 不凭通用名一条就弃图
    library = {_number_key(n) for n in library_numbers}
    wanted = match_key(matched)
    return any(
        wanted in _keys(page.names)
        and not library.isdisjoint(_number_key(n) for n in expand_listed_numbers(page.film_numbers))
        for page in pages
    )


async def _size(store: ResourceStore, url: str) -> tuple[int, int] | None:
    path: Path | None = await store.resolve(url)
    return None if path is None else await asyncio.to_thread(probe_oriented_size, path)


def bad_avatar(size: tuple[int, int] | None) -> bool:
    """量出来是横图或太小; 量不出的不算."""
    return size is not None and (size[0] > size[1] * MAX_WIDTH_RATIO or min(size) < MIN_SHORT_SIDE)


def is_xslist_image(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() == "xslist.org"


def _landscape(size: tuple[int, int]) -> bool:
    return size[0] > size[1] * MAX_WIDTH_RATIO


def _best_other(sizes: Iterable[tuple[str, tuple[int, int] | None]]) -> int:
    """xslist 以外已下到的头像里最大的长边; 一张都没有为 0."""
    return max(
        (
            max(size)
            for url, size in sizes
            if size is not None and not (_landscape(size) or is_xslist_image(url) or is_placeholder_url(url))
        ),
        default=0,
    )


async def xslist_wanted(urls: Sequence[str], store: ResourceStore) -> bool:
    """这位演员还要不要去取 xslist 的头像. 下到了但认出是坏图 / 占位图的不算「已经有够大的」."""
    bad = await store.unusable_urls(urls)
    sizes = [(url, await _size(store, url)) for url in urls if url not in bad and not is_xslist_image(url)]
    return _best_other(sizes) < XSLIST_BELOW_LONG_SIDE


async def prune_xslist(urls: Sequence[str], store: ResourceStore) -> list[str]:
    """不需要 xslist 头像时, 把还没下到的 xslist 网址从候选里去掉 (免得界面与补图再去取); 原网址仍在第一层快照里."""
    if not any(map(is_xslist_image, urls)) or await xslist_wanted(urls, store):
        return list(urls)
    return [url for url in urls if not is_xslist_image(url) or await store.resolve(url) is not None]


async def order_avatars(urls: Sequence[str], store: ResourceStore) -> list[str]:
    """去掉占位图与横图, 太小的排最后; 本地没有文件的 (量不出) 原位保留, 下到了但认出是坏图 / 占位图的排到最末.

    xslist 的图例外: 长边比别的站已下到的都大才排最前, 否则 (含没下到) 排在别的站后面; 别的站之间顺序不变.
    """
    bad = await store.unusable_urls(urls)
    broken = [url for url in urls if url in bad and not is_placeholder_url(url)]
    sizes = [(url, await _size(store, url)) for url in urls if url not in bad and not is_placeholder_url(url)]
    best = _best_other(sizes)
    first: list[str] = []
    kept: list[str] = []
    behind: list[str] = []
    small: list[str] = []
    for url, size in sizes:
        if size is not None and _landscape(size):
            continue
        if size is not None and min(size) < MIN_SHORT_SIDE:
            small.append(url)
        elif not is_xslist_image(url):
            kept.append(url)
        elif size is not None and max(size) > best:
            first.append(url)
        else:
            behind.append(url)
    return [*first, *kept, *behind, *small, *broken]
