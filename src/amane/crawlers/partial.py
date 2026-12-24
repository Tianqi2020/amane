"""(fork) 一次抓取里「没取到」的页面: 与「页面上没有」分开记.

候选页 / 补充页请求失败时, 结果照常给出, 但打上 ``MediaMetadata.partial`` 标记: 不是定论, 缓存模式下次重新请求 (``aggregate/stale.retry_decision``).
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

EDITION = "edition"
"""版次没核全: 按片长 / 线索 / 版次挑页时有候选没取到, 或通販页没取到."""
CAST = "cast"
"""演员名单不完整: 页面只直接列一部分, 完整名单没取到."""
STILLS = "stills"
"""剧照没取全."""

#: 服务器明确回答「没有这一页」的状态码: 不算没取到.
_ABSENT = frozenset({404, 410})

_MISSED: ContextVar[set[str] | None] = ContextVar("amane_missed_pages", default=None)


@contextmanager
def collecting() -> Generator[set[str]]:
    missed: set[str] = set()
    token = _MISSED.set(missed)
    try:
        yield missed
    finally:
        _MISSED.reset(token)


def is_absent(error: BaseException) -> bool:
    return getattr(error, "http_status", None) in _ABSENT


def missed(kind: str, error: BaseException | None = None) -> None:
    """记一次没取到; 明确「没有这一页」的不记."""
    bucket = _MISSED.get()
    if bucket is not None and (error is None or not is_absent(error)):
        bucket.add(kind)
