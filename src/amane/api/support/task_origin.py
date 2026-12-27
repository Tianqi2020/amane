"""(fork) 记录里的 ``task:<任务号>`` 换成发起那个任务的操作者: 界面发起的任务改的数据, 不显示成程序自动."""

import re
from collections.abc import Iterable

from ...db.repository import Repository

_TASK = re.compile(r"task:(\d+)")


async def task_origins(repo: Repository, values: Iterable[str | None]) -> dict[str, str]:
    """``task:<任务号>`` → 发起人. 查不到发起人的 (程序发起、任务已删) 不在结果里, 保留原值."""
    ids = {int(match[1]): value for value in values if value and (match := _TASK.fullmatch(value))}
    if not ids:
        return {}
    return {ids[task_id]: operator for task_id, operator in (await repo.task_initiators(ids)).items()}
