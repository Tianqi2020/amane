"""(fork) 115 来源与整理清单的表头排序: 这两张表是现算出来的, 先在内存里排好整张表再切页.

口径同 SQL 排序 (``db/review_sort``): 空值排最后, 排序键相同的保持原来的先后, 文字不分大小写.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..cloud115.classify import JunkRule
from ..cloud115.plan import Cloud115PlanKind, DeleteStep, MoveStep
from ..db.cloud115_sort import Cloud115PlanSortField, Cloud115SourceSortField
from ..db.models import SortOrder
from .models.cloud115 import Cloud115PlanReason

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from ..cloud115.plan import Blocked, Plan
    from ..cloud115.source_folders import SourceFolder
    from ..config.manager import Cloud115FolderRule

    type _Step = DeleteStep | MoveStep | Blocked

_REASON_RANK = {reason: index for index, reason in enumerate(Cloud115PlanReason)}


def _sorted[T](rows: Sequence[T], key: Callable[[T], Any], order: SortOrder | None) -> list[T]:
    """按 ``key`` 稳定排序 (降序时相同的键也保持原来的先后), 键为 ``None`` 的排最后."""
    keyed = [(key(row), row) for row in rows]
    known = sorted((pair for pair in keyed if pair[0] is not None), key=lambda p: p[0], reverse=order is SortOrder.DESC)
    return [row for _, row in known] + [row for value, row in keyed if value is None]


def _result(step: _Step) -> tuple[bool, int, str]:
    """「结果」列: 复制归档方式下先把「不复制」「移到」的分开, 再按原因 (枚举的先后), 再按里面写的位置或命中的规则."""
    apart = False
    if isinstance(step, DeleteStep):
        apart = step.kept
        if step.keeper is not None:
            reason = Cloud115PlanReason.IN_PACK if step.in_pack else Cloud115PlanReason.IDENTICAL
            detail = step.keeper.path
        else:
            keyword = step.junk is not None and step.junk.rule is JunkRule.KEYWORD
            reason = Cloud115PlanReason.JUNK_KEYWORD if keyword else Cloud115PlanReason.JUNK_EXTENSION
            detail = step.junk.value if step.junk is not None else ""
    elif isinstance(step, MoveStep):
        apart = not step.copy
        packs = step.kind is Cloud115PlanKind.NUMBER_PACKS
        reason, detail = Cloud115PlanReason.RENAME if packs else Cloud115PlanReason.ORGANIZE, step.target_path
    else:
        reason, detail = Cloud115PlanReason.OCCUPIED, step.target_path
    return apart, _REASON_RANK[reason], detail.casefold()


_PLAN_KEYS: dict[Cloud115PlanSortField, Callable[[_Step], Any]] = {
    Cloud115PlanSortField.FILE: lambda step: step.file.path.casefold(),
    Cloud115PlanSortField.RESULT: _result,
    Cloud115PlanSortField.SIZE: lambda step: step.file.size,
}


def sort_plan(plan: Plan, sort: Cloud115PlanSortField | None, order: SortOrder | None) -> Plan:
    if sort is None:
        return plan
    key = _PLAN_KEYS[sort]
    return replace(
        plan,
        deletes=_sorted(plan.deletes, key, order),
        moves=_sorted(plan.moves, key, order),
        blocked=_sorted(plan.blocked, key, order),
    )


def sort_sources(
    folders: list[SourceFolder],
    parent: str | None,
    sort: Cloud115SourceSortField | None,
    order: SortOrder | None,
    rules: Mapping[str, Cloud115FolderRule],
) -> list[SourceFolder]:
    """``parent`` 自己那一行 (直接放在里面的文件) 不显示文件夹名: 按名称排时当作空值."""
    if sort is None:
        return folders
    if sort is Cloud115SourceSortField.FILES:
        return _sorted(folders, lambda folder: folder.files, order)
    if sort is Cloud115SourceSortField.RECOGNIZED:  # (fork, Q589) 认出最多的版本名, 再按文件数
        return _sorted(folders, lambda folder: next(iter(folder.versions.most_common(1)), None), order)
    if sort is Cloud115SourceSortField.SOURCE:
        return _sorted(folders, lambda f: (rule.version or None) if (rule := rules.get(f.path)) else None, order)
    if sort is Cloud115SourceSortField.TRANSCODED:
        return _sorted(folders, lambda f: bool((rule := rules.get(f.path)) and rule.transcoded), order)
    return _sorted(folders, lambda folder: None if folder.path == parent else folder.name.casefold(), order)
