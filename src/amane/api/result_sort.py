"""(fork) 查询预设结果表的表头排序: 列是动态的, 白名单就是结果自己的列名."""

from collections.abc import Sequence
from typing import Any

from ..db.models import SortOrder


def _rank(value: Any) -> tuple[int, Any]:
    """同一列里值的类型可能混杂 (整数 / 文字 / 小数): 数值在前, 文字在后, 其它按文字形式比."""
    if isinstance(value, bool):
        return (0, int(value))
    if isinstance(value, int | float):
        return (0, value)
    if isinstance(value, str):
        return (1, value)
    return (2, str(value))


def sort_result_rows[R: Sequence[Any]](
    rows: Sequence[R], columns: Sequence[str], sort: str, order: SortOrder | None
) -> list[R]:
    """按列名排序; 空值恒排最后, 同键保持原有顺序 (稳定); 列名不在结果里抛 ``KeyError``."""
    if sort not in columns:
        raise KeyError(sort)
    idx = list(columns).index(sort)
    present = [row for row in rows if row[idx] is not None]
    missing = [row for row in rows if row[idx] is None]
    present.sort(key=lambda row: _rank(row[idx]), reverse=order is SortOrder.DESC)
    return [*present, *missing]
