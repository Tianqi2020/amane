"""(fork) 按指定网址刮削: 用户给一部片的某个站指定详情页网址 (上游 PR #578 的 fork 写法).

上游把网址刮削做成「只抓这一个站、番号取页面的」; fork 的取值靠多站互相核对, 所以改成: 其余站照常搜索,
被指定的站不搜索、直接取用户给的那一页. 指定是用户的判断 (第二层, ``db/pinned_url_models.py``), 第一层快照照常记.

- 取页: ``Crawler.fetch_pinned`` 直接取详情页, 不走搜索、片长挑片与「已知地址」的退回检查.
- 缓存: 库里该站快照就是这一页 (``source_url`` 规范化后相同) 且没被身份标记时照常复用; 否则重新请求,
  请求不到 (账号停用 / 限速 / 熔断 / 出错) 时退回旧快照 (被判为另一部片的快照照旧不用).
- 按需站与指定无关: 处理器把指定的站当点名的站, 不按需.
- 身份核对: 指定的站不自动排除、不 held、不降级、图片不禁用; 原本会被这样处置的改记存疑 (身份待审), 由用户复核.
- 页面上的番号与要找的对不上、与线索冲突都不在取页时丢弃, 交身份核对按存疑处理.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Generator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..net.urls import normalize_detail_url
from .stale import retry_decision

if TYPE_CHECKING:
    from ..crawlers.models import FetchOptions, MediaMetadata, SearchQuery
    from .identity import SiteExclusion

PINNED_BASIS = "user_pinned"
"""身份核对里因指定而改记存疑的 ``SiteExclusion.basis``."""

_PINNED: ContextVar[Mapping[str, str]] = ContextVar("pinned_urls", default=MappingProxyType({}))


@contextmanager
def pinned_urls(pins: Mapping[str, str]) -> Generator[None]:
    """本次聚合里用户指定的详情页: ``{站名 (不含语言后缀): 网址}``."""
    token = _PINNED.set(MappingProxyType(dict(pins)))
    try:
        yield
    finally:
        _PINNED.reset(token)


def pinned_url(site: str) -> str | None:
    """``site`` (可带语言后缀) 被指定的详情页网址; 没指定为 ``None``."""
    return _PINNED.get().get(site.split(":", 1)[0])


@runtime_checkable
class _PinnedFetcher(Protocol):
    async def fetch_pinned(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None: ...


class _Fetcher(Protocol):
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None: ...


async def fetch_pinned(
    crawler: _Fetcher, url: str, query: SearchQuery, options: FetchOptions | None
) -> MediaMetadata | None:
    """取指定的那一页; 不支持直接取页的来源 (插件) 照常搜索."""
    if isinstance(crawler, _PinnedFetcher):
        return await crawler.fetch_pinned(url, options)
    return await crawler.fetch(query, options)


def is_pinned(site: str) -> bool:
    return pinned_url(site) is not None


def snapshot_is_pinned_page(snapshot: Mapping[str, Any], url: str) -> bool:
    """快照取的就是指定的那一页 (``source_url`` 与指定网址规范化后相同)."""
    stored = snapshot.get("source_url")
    return isinstance(stored, str) and bool(stored) and normalize_detail_url(stored) == normalize_detail_url(url)


def pinned_cache_plan(cached: Mapping[str, Any], url: str) -> tuple[Mapping[str, Any] | None, bool]:
    """指定了网址的站怎么对待库里的快照: 返回 (可复用 / 可退回的快照, 是否先重新请求).

    被身份标记 (另一部片 / 身份待审) 的快照既不复用也不退回: 指定之后要按新的一页重新核对.
    不是指定的那一页: 先请求, 请求不到才退回它. 就是指定的那一页: 照常当缓存.
    """
    if retry_decision(cached) in ("skip", "refetch"):
        return None, False
    if not snapshot_is_pinned_page(cached, url):
        return cached, True
    return cached, False


def _as_review(exclusion: SiteExclusion) -> SiteExclusion:
    return dataclasses.replace(exclusion, needs_review=True, basis=PINNED_BASIS)


def protect_pinned(
    found: dict[str, SiteExclusion],
    held: dict[str, SiteExclusion],
    disputed: dict[str, SiteExclusion],
    by_key: tuple[MutableMapping[str, SiteExclusion], ...] = (),
) -> None:
    """身份核对的结果里撤下对指定站的处置 (原地改): 确定排除 / held 的改记存疑, ``by_key`` (降级、图片禁用等按节点键的表) 里直接去掉."""
    pins = _PINNED.get()
    if not pins:
        return
    for table in (found, held):
        for site in [s for s in table if s in pins]:
            disputed.setdefault(site, _as_review(table.pop(site)))
    for table in by_key:
        for key in [k for k, ex in table.items() if ex.site in pins]:
            del table[key]
