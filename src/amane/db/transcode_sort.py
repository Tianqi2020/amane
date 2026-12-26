"""(fork) 转码任务表的表头排序: 字段白名单与 SQL 排序子句. 口径同 ``review_sort``."""

from enum import StrEnum
from typing import Any

from sqlalchemy import case
from sqlmodel import col

from .models import SortOrder
from .review_sort import order_clauses
from .sort_rank import enum_rank
from .transcode_models import TranscodeJob, TranscodeStatus, TranscodeVerdict


class TranscodeSortField(StrEnum):
    NUMBER = "number"
    STATUS = "status"
    SOURCE_SIZE = "source_size"
    OUTPUT_SIZE = "output_size"
    """实际的输出大小: 只有估计大小的行当空值."""
    VERDICT = "verdict"
    """「片库」列: 与片库现有的比出来的结论."""


def job_order(sort: TranscodeSortField | None, order: SortOrder | None) -> list[Any]:
    key = col(TranscodeJob.match_key)
    columns = {
        # 认不出番号的比对键为空串, 当空值排最后
        TranscodeSortField.NUMBER: [case((key != "", key)), col(TranscodeJob.cd)],
        TranscodeSortField.STATUS: [enum_rank(col(TranscodeJob.status), TranscodeStatus)],
        TranscodeSortField.SOURCE_SIZE: [col(TranscodeJob.source_size)],
        TranscodeSortField.OUTPUT_SIZE: [col(TranscodeJob.output_size)],
        TranscodeSortField.VERDICT: [enum_rank(col(TranscodeJob.verdict), TranscodeVerdict)],
    }
    waiting = col(TranscodeJob.status).in_((TranscodeStatus.PENDING, TranscodeStatus.WORKING))
    default: list[Any] = [
        case((col(TranscodeJob.status) == TranscodeStatus.WORKING, 0), (waiting, 1), else_=2),
        col(TranscodeJob.urgent).desc(),
        case((waiting, col(TranscodeJob.id)), else_=-col(TranscodeJob.id)),
    ]
    return order_clauses(columns, sort, order, default)
