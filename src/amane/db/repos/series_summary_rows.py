"""(fork) 系列总览计数用的行结构: 只取算数要用的列, 不为几万部作品各建一个 ORM 对象.

这些行是纯元组, 可以放到线程里算.
"""

from collections.abc import Mapping
from typing import Any, NamedTuple

from sqlmodel import col

from ..models import SeriesCatalogWork, SeriesKindSource, SeriesWorkKind

__all__ = ["SUMMARY_COLUMNS", "SummaryWork", "summary_work"]


class SummaryWork(NamedTuple):
    id: int | None
    """一览里没有、按影片补进来的作品为 ``None``."""
    catalog_id: int
    number: str
    content_id: str | None
    title: str | None
    release: str | None
    listed_on: Mapping[str, bool] | None
    """出现过的网站; 一览里没有的影片为 ``None`` (同 ``series_unlisted.site_listing``)."""
    kind: SeriesWorkKind
    kind_source: SeriesKindSource | None
    kind_version: int
    in_source: bool
    is_new: bool
    kind_of: str | None
    """原片番号 (找得到时)."""


SUMMARY_COLUMNS: tuple[Any, ...] = tuple(col(getattr(SeriesCatalogWork, name)) for name in SummaryWork._fields)


def summary_work(work: SeriesCatalogWork) -> SummaryWork:
    """``unlisted_works`` 给出的临时对象转成同一形状."""
    return SummaryWork(
        id=None,
        catalog_id=work.catalog_id,
        number=work.number,
        content_id=work.content_id,
        title=work.title,
        release=work.release,
        listed_on=None,
        kind=work.kind,
        kind_source=work.kind_source,
        kind_version=work.kind_version,
        in_source=work.in_source,
        is_new=work.is_new,
        kind_of=work.kind_of,
    )
