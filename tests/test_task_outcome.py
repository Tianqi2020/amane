"""(fork) 全部没做成记失败, 部分没做成记警告并可重做."""

from amane import task_outcome
from amane.enums import TaskType
from amane.handlers.protocol import TaskResult


def test_every_task_type_says_how_total_failure_is_recorded() -> None:
    assert not set(task_outcome.RULES) & set(task_outcome.NO_COUNTS)
    assert set(task_outcome.RULES) | set(task_outcome.NO_COUNTS) == set(TaskType)


def test_total_failure_becomes_failed() -> None:
    result = TaskResult(success=True, result={"total": 16, "probed": 0, "unreadable": 16})
    judged = task_outcome.apply(TaskType.VIDEO_INFO_BACKFILL, {}, result)
    assert not judged.success and "16" in (judged.error or "")


def test_partial_failure_keeps_done_with_redo() -> None:
    result = TaskResult(success=True, result={"total": 3, "probed": 2, "unreadable": 1})
    judged = task_outcome.apply(TaskType.VIDEO_INFO_BACKFILL, {"library_id": 1}, result)
    assert judged.success and judged.warnings
    assert judged.retry is not None and judged.retry.payload == {"library_id": 1} and not judged.retry.network


def test_clean_result_is_untouched() -> None:
    result = TaskResult(success=True, result={"total": 2, "probed": 2, "unreadable": 0})
    judged = task_outcome.apply(TaskType.VIDEO_INFO_BACKFILL, {}, result)
    assert judged.success and not judged.warnings and judged.retry is None


def test_unreachable_model_total_failure_is_retryable() -> None:
    result = TaskResult(success=True, result={"failed": 2, "translated": 0, "failures": ["演员甲: unreachable"]})
    judged = task_outcome.apply(TaskType.ACTOR_OVERVIEW_TRANSLATE, {"actor_ids": [1]}, result)
    assert not judged.success and judged.retry is not None and judged.retry.network
