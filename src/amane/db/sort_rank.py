"""(fork) 表头排序里枚举列的 SQL 排序键: 按枚举定义的先后, 不按英文代码的字母."""

from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, case


def enum_rank(column: Any, members: type[StrEnum]) -> ColumnElement[int]:
    """``column`` 的值在 ``members`` 里排第几; 空值或认不得的值为 ``NULL``."""
    return case(*((column == member, index) for index, member in enumerate(members)))
