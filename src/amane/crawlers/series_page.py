"""(fork, 清单 A-21) 按需抓来源站的系列页: 这部片的系列名库里没有第二部在用时, 看站点的系列页还列了哪些作品.

要不要抓由刮削处理器按库内统计决定 (``series_page_wanted``), 爬虫解析详情页时问 ``wants_series_page``. 列出的作品记进本站的影片快照
(``MediaMetadata.series_works``, 第一层), 系列闸拿它们当「这个系列名不止一部在用」的证据.
系列页抓取失败不丢详情页, 失败原因交给处理器, 与影片页失败走同一套单站重试 (``handlers/site_failures``).
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

from ..net.errors import SourceError

SeriesPageWanted = Callable[[str, str], bool]
"""(番号, 系列名) -> 要不要抓这个系列的系列页."""

_WANTED: ContextVar[SeriesPageWanted | None] = ContextVar("series_page_wanted", default=None)
_FAILED: ContextVar[dict[str, SourceError] | None] = ContextVar("series_page_failed", default=None)


@contextmanager
def series_page_wanted(
    wanted: SeriesPageWanted | None, failed: dict[str, SourceError] | None = None
) -> Generator[None]:
    """``failed`` 收抓系列页失败的站 → 原因."""
    token, failed_token = _WANTED.set(wanted), _FAILED.set(failed)
    try:
        yield
    finally:
        _WANTED.reset(token)
        _FAILED.reset(failed_token)


def wants_series_page(number: str, series: str) -> bool:
    wanted = _WANTED.get()
    return wanted is not None and wanted(number, series)


def note_series_page_failure(site: str, error: SourceError) -> None:
    if (failed := _FAILED.get()) is not None:
        failed[site] = error
