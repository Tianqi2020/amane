"""(fork) 任务结果里的「完成但有问题」: 通用的 ``warnings`` 列表 (步骤、对象、原因、条数).

处理器填 ``TaskResult.warnings``, 落在 ``tasks.result`` 的 ``_warnings`` 键 (不需要迁移), 任务接口以 ``warnings`` 字段带出.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from pydantic import BaseModel, Field, ValidationError

RESULT_KEY = "_warnings"


class TaskWarning(BaseModel):
    step: str
    """哪一步."""
    subject: str = ""
    """对哪个对象 (番号、演员名、文件名等)."""
    reason: str
    count: int = 1
    code: str = ""
    """界面按它取中英文案 (``params`` 填进去); 空 = 直接显示 ``step`` / ``reason``."""
    params: dict[str, str] = Field(default_factory=dict)


def merge_into(result: dict | None, warnings: Iterable[TaskWarning]) -> dict | None:
    """把警告并进结果载荷; 没有警告时原样返回."""
    items = [w.model_dump(mode="json") for w in warnings]
    if not items:
        return result
    return {**(result or {}), RESULT_KEY: items}


def from_result(result: Mapping[str, object] | None) -> list[TaskWarning]:
    """读不懂的项跳过."""
    raw = (result or {}).get(RESULT_KEY)
    out: list[TaskWarning] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            out.append(TaskWarning.model_validate(item))
        except ValidationError:
            continue
    return out
