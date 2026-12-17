"""(fork) 审核列表的服务端排序: 表头点选的字段白名单与 SQL 排序子句.

字段枚举逐表声明 (OpenAPI 里是各自的枚举, 非法值 422); 列映射在各 repo 方法里按枚举给出, 禁止反射任意列名.
排序键相同时仍按该列表原有的默认顺序排, 翻页才稳定; 空值一律排最后.
"""

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement

from .models import SortOrder


class NfoReviewSortField(StrEnum):
    NUMBER = "number"
    FIELD = "field"
    VERDICT = "verdict"
    CONFIDENCE = "confidence"
    UPDATED_AT = "updated_at"


class IdentityReviewSortField(StrEnum):
    NUMBER = "number"
    PATH = "path"
    DIFFERENCES = "differences"
    VERDICT = "verdict"
    CONFIDENCE = "confidence"
    UPDATED_AT = "updated_at"


class SeriesFolderReviewSortField(StrEnum):
    NUMBER = "number"
    FOLDER = "folder"
    SERIES = "series"
    STATUS = "status"
    UPDATED_AT = "updated_at"


class CostarSortField(StrEnum):
    NUMBER = "number"
    NAME = "name"
    SOURCES = "sources"
    REASON = "reason"
    UPDATED_AT = "updated_at"


class FacetDedupSortField(StrEnum):
    KIND = "kind"
    NAMES = "names"
    VERDICT = "verdict"
    CREATED_AT = "created_at"


class UnmaskSortField(StrEnum):
    NUMBER = "number"
    FIELD = "field"
    PENDING = "pending"


class TagTranslationSortField(StrEnum):
    SOURCE = "source"
    TRANSLATED = "translated"
    MANUAL = "manual"


class OutputSortField(StrEnum):
    PATH = "path"
    KIND = "kind"
    CHECK_STATUS = "check_status"
    CHECK_DETAIL = "check_detail"


class OutputStaleSortField(StrEnum):
    """(fork) 成果清单「需要重写的 NFO」表: 番号 / 变了的字段 (按字段键文本) / 路径."""

    NUMBER = "number"
    FIELDS = "fields"
    PATH = "path"


class RecomputeResultSortField(StrEnum):
    """(fork) 离线重算逐片结果表: 番号 / 状态 (按 differs, needs_model, failed, same 的语义顺序) / 变了的字段 (按字段键文本)."""

    NUMBER = "number"
    STATUS = "status"
    CHANGED_FIELDS = "changed_fields"


class StaleProvenanceSortField(StrEnum):
    NUMBER = "number"
    RECORDED_AT = "recorded_at"


class ForumTrackingSortField(StrEnum):
    NUMBER = "number"
    STATUS = "status"
    ORIGIN = "origin"
    NEXT_SEARCH_AT = "next_search_at"
    LAST_SEARCHED_AT = "last_searched_at"
    STOP_AFTER = "stop_after"


class FilmRuleSortField(StrEnum):
    KIND = "kind"
    NUMBER = "number"
    SOURCE = "source"
    TARGET = "target"
    TASK = "task"
    TIME = "time"


def order_clauses[E: StrEnum](
    columns: Mapping[E, Sequence[Any]],
    sort: E | None,
    order: SortOrder | None,
    default: Sequence[Any],
) -> list[Any]:
    """``sort`` 为空时原样返回默认顺序; 否则按所选字段 (升序或降序, 空值最后), 再按默认顺序破平."""
    if sort is None:
        return list(default)
    cols = columns.get(sort)
    if cols is None:
        raise ValueError(f"unmapped sort field: {sort}")
    out: list[Any] = []
    for c in cols:
        expr: ColumnElement[Any] = c
        out.append(expr.desc().nulls_last() if order is SortOrder.DESC else expr.asc().nulls_last())
    return [*out, *default]
