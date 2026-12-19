"""系列补全清单列表的筛选、排序与分页 (纯函数, 作用在 ``list_series_catalog_summaries`` 的结果上).

口径:
- 种类筛选按「清单里**有**该种类的作品」匹配, 选了多个种类取并集 (与旧的「显示只有非正片的系列」开关一致:
  清单里只要有一部正片就会出现, 只有重发 / 分割版 / 合集的清单才被藏起来);
- 「拿不准」是正片的一个子集 (``SeriesCatalogSummary.unsure``), 单独成项; 「正片」不含拿不准的;
- 一部作品都没有的清单 (还没刷新过) 归入「正片」, 免得默认被藏起来.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from ...utils.name_key import match_key
from ..models import SeriesWorkKind, SeriesWorkStatus
from .series_catalogs import SeriesCatalogSummary


class SeriesKindFilter(StrEnum):
    """筛选用的作品种类 = 作品种类 (``SeriesWorkKind``) 加上「拿不准」."""

    ORIGINAL = "original"
    EDITION = "edition"
    COMPILATION = "compilation"
    REISSUE = "reissue"
    SPLIT = "split"
    UNSURE = "unsure"


DEFAULT_KINDS: tuple[SeriesKindFilter, ...] = (
    SeriesKindFilter.ORIGINAL,
    SeriesKindFilter.EDITION,
    SeriesKindFilter.UNSURE,
)
"""页面默认勾选: 藏起重发 / 分割版 / 合集; 「拿不准」可能是正片, 不藏."""

SeriesGapFilter = Literal["has_gap", "complete"]
SeriesSortField = Literal["default", "series", "error", "refreshed", "subscribed", "new"]


@dataclass(frozen=True)
class SeriesCatalogQuery:
    q: str | None = None
    kinds: frozenset[SeriesKindFilter] | None = None
    """``None`` 不按种类筛."""
    gap: SeriesGapFilter | None = None
    """``has_gap`` 有没有的作品 (缺口); ``complete`` 全齐 (有作品且没缺口)."""
    subscribed: bool | None = None
    has_new: bool | None = None
    has_error: bool | None = None
    sort: SeriesSortField = "default"
    descending: bool = False


def kinds_present(summary: SeriesCatalogSummary) -> frozenset[SeriesKindFilter]:
    out: set[SeriesKindFilter] = set()
    if summary.total - summary.unsure > 0 or (summary.total == 0 and summary.limited == 0):
        out.add(SeriesKindFilter.ORIGINAL)
    if summary.unsure > 0:
        out.add(SeriesKindFilter.UNSURE)
    for kind, count in summary.limited_kinds.items():
        if count > 0 and kind is not SeriesWorkKind.ORIGINAL:
            out.add(SeriesKindFilter(kind.value))
    return frozenset(out)


def _names(summary: SeriesCatalogSummary) -> list[str]:
    return [summary.catalog.name, *(ref.name for ref in summary.series)]


def _term_hits(summary: SeriesCatalogSummary, term: str) -> bool:
    names = _names(summary)
    low = term.casefold()
    key = match_key(term)
    return (
        low in summary.catalog.dmm_series_id.casefold()
        or any(low in name.casefold() for name in names)
        or (key != "" and any(key in match_key(name) for name in names))
    )


def matches_text(summary: SeriesCatalogSummary, text: str | None) -> bool:
    """按空白分词, 每个词都要命中: 日文系列名 / 本地系列名 (含中文) / DMM 系列 ID.

    名字另按 ``match_key`` 比对, 全半角、简繁与标点差异不影响命中.
    """
    return all(_term_hits(summary, term) for term in (text or "").split())


def _missing(summary: SeriesCatalogSummary) -> int:
    return summary.counts[SeriesWorkStatus.MISSING]


def matches_other(summary: SeriesCatalogSummary, query: SeriesCatalogQuery) -> bool:
    """除种类以外的条件 (种类各项的计数要在这些条件下统计)."""
    if not matches_text(summary, query.q):
        return False
    if query.gap == "has_gap" and _missing(summary) == 0:
        return False
    if query.gap == "complete" and (_missing(summary) > 0 or summary.total == 0):
        return False
    if query.subscribed is not None and (summary.catalog.subscribed_at is not None) != query.subscribed:
        return False
    if query.has_new is not None and (summary.new > 0) != query.has_new:
        return False
    return query.has_error is None or (summary.catalog.refresh_error is not None) == query.has_error


def kind_counts(summaries: Iterable[SeriesCatalogSummary], query: SeriesCatalogQuery) -> dict[SeriesKindFilter, int]:
    """每个种类选项旁的数: 满足其它条件、且有该种类作品的清单数."""
    counts = dict.fromkeys(SeriesKindFilter, 0)
    for summary in summaries:
        if matches_other(summary, query):
            for kind in kinds_present(summary):
                counts[kind] += 1
    return counts


def matches(summary: SeriesCatalogSummary, query: SeriesCatalogQuery) -> bool:
    if not matches_other(summary, query):
        return False
    return query.kinds is None or not query.kinds.isdisjoint(kinds_present(summary))


def _series_name(summary: SeriesCatalogSummary) -> str:
    return (summary.series[0].name if summary.series else summary.catalog.name).casefold()


def sort_summaries(summaries: Sequence[SeriesCatalogSummary], query: SeriesCatalogQuery) -> list[SeriesCatalogSummary]:
    """``default``: 缺口多的在前, 同缺口按系列名 (入参已是这个顺序时保持); 其它按列排, 空值恒排最后."""
    base = sorted(summaries, key=lambda s: (-_missing(s), s.catalog.name, s.catalog.id or 0))
    if query.sort == "default":
        return base

    def value(summary: SeriesCatalogSummary) -> str | int | float | None:
        match query.sort:
            case "series":
                return _series_name(summary)
            case "error":
                return summary.catalog.refresh_error or None
            case "refreshed":
                at = summary.catalog.refreshed_at
                return at.timestamp() if at else None
            case "subscribed":
                at = summary.catalog.subscribed_at
                return at.timestamp() if at else None
            case "new":
                return summary.new
        return None

    keyed = [(value(s), s) for s in base]
    present = [(v, s) for v, s in keyed if v is not None]
    empty = [s for v, s in keyed if v is None]
    present.sort(key=lambda pair: pair[0], reverse=query.descending)  # pyright: ignore[reportArgumentType, reportReturnType]
    return [s for _, s in present] + empty
