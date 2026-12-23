"""一部片在论坛上找到的链接里, 哪些能交给 115 云下载, 先交哪些.

次序同「下载」页的链接清单 (``forum.ranking.order_links``). 一次交一组: 一条磁力, 或同一个帖子、同一种来源、
同一清晰度的全部 ed2k (分集与分卷缺一条就不完整).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote

from ...enums import ForumQuality, ForumSource
from ...forum.quality import parse_quality
from ...forum.ranking import order_links

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from ...config import ForumConfig
    from ...db.repos import LinkRow
    from ...db.repository import Repository

_ED2K_SOURCES = (ForumSource.ED2K_115_VIDEO, ForumSource.ED2K_115_ARCHIVE)
CLOUD_SOURCES = (*_ED2K_SOURCES, ForumSource.MAGNET)
"""115 云下载收的来源."""
_ED2K = re.compile(r"ed2k://\|file\|(?P<name>[^|]+)\|(?P<size>\d+)\|(?P<hash>[0-9a-f]{32})\|", re.IGNORECASE)
_BTIH = re.compile(r"\bbtih:(?P<hash>[0-9a-z]+)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class LinkSet:
    """一起交的几条链接."""

    resource_id: str
    title: str
    source: ForumSource
    urls: tuple[str, ...]
    size: int | None
    """总字节数; 磁力里没写, 为空."""

    @property
    def key(self) -> str:
        """认出试过的这一组; 几个帖子给的是同一组链接时相同."""
        text = "\n".join(sorted(content_key(url) for url in self.urls))
        return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


def content_key(url: str) -> str:
    """同一个内容的链接写法可以不同 (文件名、附带的服务器), 按里面的校验值认."""
    found = _ED2K.search(url) or _BTIH.search(url)
    return found["hash"].lower() if found is not None else url


def _sets(resource_id: str, title: str, source: ForumSource, urls: Iterable[str]) -> list[LinkSet]:
    if source is ForumSource.MAGNET:
        return [LinkSet(resource_id, title, source, (url,), None) for url in urls]
    groups: dict[ForumQuality, dict[str, tuple[str, int]]] = {}
    for url in urls:
        if (found := _ED2K.search(url)) is not None:
            quality = parse_quality(unquote(found["name"]))
            groups.setdefault(quality, {}).setdefault(found["hash"].lower(), (url, int(found["size"])))
    return [
        LinkSet(
            resource_id, title, source, tuple(url for url, _ in items.values()), sum(size for _, size in items.values())
        )
        for items in groups.values()
    ]


def link_sets(
    links: Sequence[LinkRow], titles: dict[str, str], with_subtitle: set[str], cfg: ForumConfig
) -> list[LinkSet]:
    """能交的各组, 先交的在前; 内容相同的只留第一组."""
    qualities = {quality: index for index, quality in enumerate(cfg.ordered_qualities())}
    ordered = order_links(
        [link for link in links if link.source in CLOUD_SOURCES],
        with_subtitle,
        cfg.ordered_sources(),
        first_only=False,
        post_order=cfg.post_order,
        quality_rank={rid: qualities[parse_quality(title)] for rid, title in titles.items()},
    )
    urls: dict[tuple[str, str], list[str]] = {}
    for link in ordered:
        urls.setdefault((link.resource_id, link.source), []).append(link.value)
    found: dict[str, LinkSet] = {}
    for (resource_id, source), values in urls.items():
        sets = _sets(resource_id, titles.get(resource_id, ""), ForumSource(source), values)
        if source != ForumSource.MAGNET:
            sets.sort(key=lambda item: qualities[parse_quality(unquote(item.urls[0]))])
        for item in sets:
            found.setdefault(item.key, item)
    return list(found.values())


async def film_link_sets(repo: Repository, cfg: ForumConfig, number: str) -> list[LinkSet]:
    links = await repo.forum_links_of(number)
    ids = {link.resource_id for link in links}
    posts = await repo.forum_resources_by_ids(ids)
    return link_sets(
        links,
        {resource_id: post.title for resource_id, post in posts.items()},
        await repo.forum_subtitle_resource_ids(ids),
        cfg,
    )


async def post_passwords(repo: Repository, number: str, resource_id: str) -> list[str]:
    """帖子里写的解压密码."""
    links = await repo.forum_links_of(number)
    return list(
        dict.fromkeys(link.unzip_password for link in links if link.resource_id == resource_id and link.unzip_password)
    )
