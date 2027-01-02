"""(fork) 进程内页面缓存的写入: 清过期、限条数 (``sites/avwiki_perfect`` 与 ``sites/sougouwiki_film`` 共用)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .http import CapturedPage


def put_bounded[T](
    cache: dict[str, tuple[float, T, list[CapturedPage]]],
    url: str,
    value: T,
    pages: list[CapturedPage],
    *,
    ttl: float,
    limit: int,
) -> None:
    """条目是 ``(写入时刻, 解析结果, 页面)``: 先清过期项, 超过 ``limit`` 丢最早写入的."""
    now = time.monotonic()
    for key in [k for k, (at, _value, _pages) in cache.items() if now - at >= ttl]:
        del cache[key]
    cache.pop(url, None)
    cache[url] = (now, value, pages)
    while len(cache) > limit:
        del cache[next(iter(cache))]
