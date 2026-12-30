"""(fork, 清单 A-21) 按需抓来源站的系列页: 这部片的系列名库里没有第二部在用时, 看站点的系列页还列了哪些作品.

要不要抓由刮削处理器按库内统计决定 (``series_page_wanted``), 爬虫解析详情页时问 ``wants_series_page``. 库里这部片的快照已经记着
同一系列名的系列页作品时不再抓, 原样沿用 (``kept_series_works``; 新快照替换旧的, 不带上就丢了依据). 列出的作品记进本站的影片快照
(``MediaMetadata.series_works``, 第一层), 系列闸拿它们当「这个系列名不止一部在用」的证据.
系列页抓取失败不丢详情页, 失败原因交给处理器, 与影片页失败走同一套单站重试 (``handlers/site_failures``).
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

from ..net.errors import SourceError
from ..utils.name_key import match_key

SeriesPageWanted = Callable[[str, str, str], bool]
"""(番号, 系列名, 本站片名) -> 要不要抓这个系列的系列页."""

_WANTED: ContextVar[SeriesPageWanted | None] = ContextVar("series_page_wanted", default=None)
_FAILED: ContextVar[dict[str, SourceError] | None] = ContextVar("series_page_failed", default=None)
_KEPT: ContextVar[Mapping[str, list[list[str]]] | None] = ContextVar("series_page_kept", default=None)


def stored_series_works(raw: Mapping[str, object] | None) -> dict[str, list[list[str]]]:
    """库里这部片各快照记着的系列页作品: 系列比对键 -> ``[[番号, 片名]]``."""
    found: dict[str, list[list[str]]] = {}
    for snap in (raw or {}).values():
        if not isinstance(snap, Mapping):
            continue
        series, works = snap.get("series"), snap.get("series_works")
        if isinstance(series, str) and isinstance(works, list) and works and (key := match_key(series)):
            found[key] = works
    return found


@contextmanager
def series_page_wanted(
    wanted: SeriesPageWanted | None,
    failed: dict[str, SourceError] | None = None,
    kept: Mapping[str, list[list[str]]] | None = None,
) -> Generator[None]:
    """``failed`` 收抓系列页失败的站 → 原因; ``kept`` 是库里已经记着的系列页作品 (``stored_series_works``)."""
    token, failed_token, kept_token = _WANTED.set(wanted), _FAILED.set(failed), _KEPT.set(kept)
    try:
        yield
    finally:
        _WANTED.reset(token)
        _FAILED.reset(failed_token)
        _KEPT.reset(kept_token)


def wants_series_page(number: str, series: str, title: str = "") -> bool:
    wanted = _WANTED.get()
    return wanted is not None and wanted(number, series, title)


def kept_series_works(series: str) -> list[list[str]]:
    """库里已经记着的这个系列名的系列页作品; 没有为空."""
    return list((_KEPT.get() or {}).get(match_key(series), []))


def note_series_page_failure(site: str, error: SourceError) -> None:
    if (failed := _FAILED.get()) is not None:
        failed[site] = error
