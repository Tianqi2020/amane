"""(fork) 全部没做成记失败, 部分没做成记警告并可重做."""

import pytest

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


@pytest.mark.parametrize(
    ("task_type", "result"),
    [
        # 一句话介绍超时 (不算进失败数), 同时有演员因质量原因失败
        (TaskType.ACTOR_OVERVIEW_TRANSLATE, {"failed": 1, "translated": 3, "failures": ["甲: names_altered"]}),
        # 名称中文版第 1 次超时、第 2 次救回, 另一个名字输出不合格
        (
            TaskType.NAME_LOCALIZE,
            {"kinds": {"actor": {"machine_failed": 1, "machine_ok": 3}}, "failures": ["乙: invalid_output"]},
        ),
    ],
)
def test_a_recovered_timeout_does_not_turn_quality_failures_into_network_ones(
    task_type: TaskType, result: dict
) -> None:
    """(fork, Q515) 途中记过「连不上」, 但失败条目自己的原因不是网络: 不按网络原因排重做."""
    judged = task_outcome.judge(task_type, {}, TaskResult(success=True, result=result), network="翻译 / 模型服务连不上")
    assert judged.retry is None or not judged.retry.network
