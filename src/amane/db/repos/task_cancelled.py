"""(fork) 取消的任务以 ``FAILED`` + 取消文案落库; 这里给出「取消」与「真失败」的查询条件, 计数、筛选、后续失败都按它区分.

只改读法不改记录: 存量的取消任务 (含系统改排的) 随之显示为「已取消」、不计入失败.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import not_, or_
from sqlmodel import col

from ..models import TASK_CANCEL_ERROR, TASK_CANCEL_SYSTEM_ERROR, Task, TaskStatus

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement


def cancel_error_clause() -> ColumnElement[bool]:
    """错误文案是用户取消或系统取消 (前缀匹配, 后者可带原因); 与 ``is_cancel_error`` 同语义."""
    return or_(col(Task.error) == TASK_CANCEL_ERROR, col(Task.error).startswith(TASK_CANCEL_SYSTEM_ERROR))


def not_cancelled_clause() -> ColumnElement[bool]:
    """不是「已取消」的行: 按 ``FAILED`` 筛选时取消的不算."""
    return or_(
        col(Task.status) != TaskStatus.FAILED,
        col(Task.error).is_(None),
        not_(cancel_error_clause()),
    )
