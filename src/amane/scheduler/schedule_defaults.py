"""(fork) 新建定时任务时没给的设置用什么 (HTTP 接口与 AI 助手共用)."""

from collections.abc import Collection
from typing import Any

from ..db.models import RoutineType

__all__ = ["default_enabled", "default_payload"]

_DISABLED_BY_DEFAULT = frozenset({RoutineType.ACTOR_REFRESH, RoutineType.SERIES_REFRESH})
_POSTER_WINDOW = {"window_start": "02:00", "window_end": "08:00"}


def default_enabled(task_type: RoutineType) -> bool:
    """更新演员资料、刷新系列清单 (用户 12-09: 建好但不启用) 默认停用, 其它默认启用."""
    return task_type not in _DISABLED_BY_DEFAULT


def default_payload(task_type: RoutineType, payload: dict[str, Any], given: Collection[str]) -> dict[str, Any]:
    """海报超分默认只在夜里跑 (用户 12-10: 02:00-08:00); 两个时间窗字段给了任意一个 (含 null) 就照给的."""
    if task_type is RoutineType.POSTER_UPSCALE and not set(_POSTER_WINDOW) & set(given):
        return payload | _POSTER_WINDOW
    return payload
