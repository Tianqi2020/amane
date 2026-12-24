"""OUTPUTS_CHECK 与会改名 / 挪动库内文件的任务互斥 (核对读文件, 与 Windows / SMB 的共享冲突可能让同一时刻的改名失败)."""

import pytest

from amane.db.models import TaskType
from amane.scheduler.worker import MUTUALLY_EXCLUSIVE_TYPES, AsyncWorker

RENAMING = (
    TaskType.ORGANIZE,
    TaskType.DELETE,
    TaskType.DISCARD,
    TaskType.DISCARD_RESTORE,
    TaskType.LEGACY_CLEANUP,
    TaskType.TEST_MODE_UNDO,
    TaskType.POSTER_UPSCALE,
    TaskType.NFO_FIELD_SYNC,
    TaskType.NFO_TAG_REPAIR,
    TaskType.DISCARD_MOVIE_NFO,
    TaskType.SCAN_INVALID,
    TaskType.REFRESH,
    TaskType.FILE_MARKS,
    TaskType.TRANSCODE_REPLACE,
)


def blocked_while_running(*running: TaskType) -> set[TaskType]:
    worker = AsyncWorker.__new__(AsyncWorker)
    worker._active_types = dict(enumerate(running))
    return worker._exclusive_blocked()


@pytest.mark.parametrize("renaming", RENAMING)
def test_check_and_renaming_tasks_never_run_together(renaming: TaskType) -> None:
    assert TaskType.OUTPUTS_CHECK in blocked_while_running(renaming)
    assert renaming in blocked_while_running(TaskType.OUTPUTS_CHECK)


@pytest.mark.parametrize("renaming", RENAMING)
def test_sources_backfill_and_renaming_tasks_never_run_together(renaming: TaskType) -> None:
    """回填 (读媒体库里的旧 NFO) 与核对互斥的那一串会改名 / 挪文件的任务逐对互斥, 不只和核对."""
    assert TaskType.SOURCES_BACKFILL in blocked_while_running(renaming)
    assert renaming in blocked_while_running(TaskType.SOURCES_BACKFILL)


def test_renaming_tasks_do_not_block_each_other() -> None:
    """成对而不并成一组: 整理与删除同时在跑时, 整理仍可认领新任务, 只有核对被挡."""
    blocked = blocked_while_running(TaskType.ORGANIZE, TaskType.DELETE)
    assert blocked == {TaskType.OUTPUTS_CHECK, TaskType.SOURCES_BACKFILL}
    assert TaskType.ORGANIZE not in blocked


def test_unrelated_tasks_are_not_blocked_by_check() -> None:
    # 补全来源库 (SOURCES_BACKFILL) 与核对互斥是另一类原因 (它们读同一批文件), 单独测
    assert blocked_while_running(TaskType.OUTPUTS_CHECK) == set(RENAMING) | {TaskType.SOURCES_BACKFILL}
    assert blocked_while_running(TaskType.SOURCES_BACKFILL) == set(RENAMING) | {TaskType.OUTPUTS_CHECK}


def test_sources_backfill_and_check_never_run_together() -> None:
    assert TaskType.OUTPUTS_CHECK in blocked_while_running(TaskType.SOURCES_BACKFILL)
    assert TaskType.SOURCES_BACKFILL in blocked_while_running(TaskType.OUTPUTS_CHECK)
    assert all(
        TaskType.OUTPUTS_CHECK in group or TaskType.SOURCES_BACKFILL in group
        for group in MUTUALLY_EXCLUSIVE_TYPES[1:]
        if TaskType.JAVLIBRARY_WANT not in group  # 账号写入互斥组与核对无关
        and TaskType.CLOUD115_APPLY not in group  # 115 网盘互斥组只碰 115, 与本地文件的核对无关
    )


def test_recompute_never_runs_with_name_merging_tasks_but_does_with_scrape() -> None:
    blocked = blocked_while_running(TaskType.RECOMPUTE)
    assert {
        TaskType.FACET_NAMES_SYNC,
        TaskType.FACET_DEDUP,
        TaskType.ACTOR_DUP_MERGE,
        TaskType.REVIEW_REJUDGE,
    } <= blocked
    assert TaskType.SCRAPE not in blocked and TaskType.ORGANIZE not in blocked


def test_cloud115_scan_and_apply_never_run_together_but_do_with_local_tasks() -> None:
    assert blocked_while_running(TaskType.CLOUD115_SCAN) == {TaskType.CLOUD115_APPLY}
    assert blocked_while_running(TaskType.CLOUD115_APPLY) == {TaskType.CLOUD115_SCAN}
