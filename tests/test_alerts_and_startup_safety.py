"""(fork) 启动不自己排整理; 告警能灭、按连续算、按文件合并; 有问题的任务筛得出; 后台任务出错不打断关闭."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.config.manager import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.media import image_upkeep
from amane.scheduler.revive import START_FILE, revive_transient_failed, swap_start_stamp
from amane.sources.store import SourcesStore
from amane.task_warnings import RESULT_KEY

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


@pytest.mark.asyncio
async def test_startup_does_not_requeue_organize(repo: Repository, board: AlertBoard) -> None:
    organize = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1, "media_file_ids": [1]})
    refresh = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    for task in (organize, refresh):
        assert task.id is not None
        await repo.fail_task(task.id, "database is locked")

    assert await revive_transient_failed(repo, (TaskType.ORGANIZE, TaskType.REFRESH), HotSettings()) == 1

    status = {t.type: t.status for t in await repo.list_tasks()}
    assert status == {TaskType.ORGANIZE: TaskStatus.FAILED, TaskType.REFRESH: TaskStatus.QUEUED}
    [alert] = board.items()
    assert "1 个整理任务" in alert.params["title"]


@pytest.mark.asyncio
async def test_startup_does_not_requeue_an_old_cloud115_apply(repo: Repository, board: AlertBoard) -> None:
    task = await repo.create_task(TaskType.CLOUD115_APPLY, {"undo_batch": 3})
    assert task.id is not None
    await repo.fail_task(task.id, "database is locked")

    assert await revive_transient_failed(repo, (TaskType.CLOUD115_APPLY,), HotSettings()) == 0

    assert [t.status for t in await repo.list_tasks()] == [TaskStatus.FAILED]


@pytest.mark.parametrize(
    ("task_type", "payload"),
    [
        (TaskType.TRANSCODE_REPLACE, {}),
        (TaskType.NFO_FIELD_SYNC, {}),
        (TaskType.NFO_TAG_REPAIR, {}),
        (TaskType.DISCARD_MOVIE_NFO, {}),
        (TaskType.DISCARD_DATA_PACK, {}),
        (TaskType.FACET_DEDUP, {"sync_nfo": True}),
        (TaskType.ACTOR_SCRAPE, {"actor_id": 1, "sync_nfo": True}),
        (TaskType.ACTOR_DUP_MERGE, {"sync_nfo": True}),
        (TaskType.REVIEW_REJUDGE, {"sync_nfo": True}),
        (TaskType.REFRESH, {"library_id": 1}),
        (TaskType.FILE_MARKS, {"media_file_ids": [1]}),
        (TaskType.POSTER_UPSCALE, {}),
    ],
)
@pytest.mark.asyncio
async def test_startup_does_not_requeue_tasks_that_write_the_library(
    repo: Repository, board: AlertBoard, task_type: TaskType, payload: dict[str, Any]
) -> None:
    hot = HotSettings()
    hot.facet_dedup.sync_nfo = True
    hot.file_marks.auto_update = True
    task = await repo.create_task(task_type, payload)
    assert task.id is not None
    await repo.fail_task(task.id, "database is locked")

    assert await revive_transient_failed(repo, (task_type,), hot) == 0

    # 按任务本身看: 改库的几类另排了只读的过期检查 (``NFO_LAG_TYPES``)
    left = await repo.get_task(task.id)
    assert left is not None and left.status == TaskStatus.FAILED
    [alert] = board.items()
    assert (alert.code, alert.params) == ("revive_skipped_writes", {"value": "1"})
    assert failures.dismiss(alert.key)
    assert board.items() == []


@pytest.mark.asyncio
async def test_startup_requeues_tasks_that_only_write_the_database(repo: Repository, board: AlertBoard) -> None:
    hot = HotSettings()
    hot.facet_dedup.sync_nfo = True
    hot.file_marks.auto_update = False
    types = (TaskType.FACET_DEDUP, TaskType.ACTOR_SCRAPE, TaskType.REFRESH)
    payloads: list[dict[str, object]] = [{}, {"actor_id": 1}, {"library_id": 1}]
    for task_type, payload in zip(types, payloads, strict=True):
        task = await repo.create_task(task_type, payload)
        assert task.id is not None
        await repo.fail_task(task.id, "database is locked")

    assert await revive_transient_failed(repo, types, hot) == 3

    assert board.items() == []


def test_dismiss_clears_one_alert_and_its_count(board: AlertBoard) -> None:
    failures.note("a", "甲", "x", threshold=1)
    failures.note("b", "乙", "x", threshold=1)

    assert failures.dismiss("background_failure:a")

    assert [a.params["title"] for a in board.items()] == ["乙"]
    failures.note("a", "甲", "x", threshold=2)
    assert len(board.items()) == 1
    assert not failures.dismiss("corner_window_required")


def test_per_file_alerts_are_merged(board: AlertBoard) -> None:
    for name in ("TEST-001.mp4", "TEST-002.mp4"):
        failures.item("left", name, "有 {n} 个文件没放回", f"{name}: 原位置被占用", hint="请从回收站还原")

    [alert] = board.items()
    assert alert.params["title"] == "有 2 个文件没放回"
    assert "TEST-001.mp4" in alert.params["details"]
    failures.item_ok("left", "TEST-001.mp4")
    assert board.items()[0].params["title"] == "有 1 个文件没放回"
    failures.item_ok("left", "TEST-002.mp4")
    assert board.items() == []


def test_old_failures_do_not_add_up(board: AlertBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(failures.time, "monotonic", lambda: now[0])
    for _ in range(3):
        failures.note("step", "一直没做成", "x", window=600)
        now[0] += 3600
    assert board.items() == []
    for _ in range(3):
        failures.note("step", "一直没做成", "x", window=600)
    assert len(board.items()) == 1


@pytest.mark.asyncio
async def test_successful_source_read_resets_the_count(tmp_path: Path, board: AlertBoard) -> None:
    store = SourcesStore(tmp_path / "sources.db")
    try:
        failures.note("sources_read", "来源库一直读不出", "x")
        failures.note("sources_read", "来源库一直读不出", "x")
        assert await store.live_since() is None
        failures.note("sources_read", "来源库一直读不出", "x")
        assert board.items() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_tasks_with_warnings_can_be_filtered(repo: Repository) -> None:
    clean = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    noisy = await repo.create_task(TaskType.REFRESH, {"library_id": 2})
    assert clean.id is not None
    assert noisy.id is not None
    results: list[dict[str, object]] = [{"a": 1}, {RESULT_KEY: [{"step": "s", "reason": "r"}]}]
    for task_id, result in zip((clean.id, noisy.id), results, strict=True):
        assert await repo.claim_next_task() is not None  # 只有运行中的任务记得上结果
        assert await repo.complete_task(task_id, result)

    found = await repo.list_tasks(has_warnings=True, roots_only=True)

    assert [t.id for t in found] == [noisy.id]
    assert await repo.count_tasks(has_warnings=True, roots_only=True) == 1


@pytest.mark.asyncio
async def test_image_upkeep_error_is_reported_not_raised(
    tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(image_upkeep, "_upkeep", broken)

    await image_upkeep.run_image_upkeep(None, None, None, None, tmp_path, delay=0)  # type: ignore[arg-type]

    assert len(board.items()) == 1
    await asyncio.sleep(0)


@pytest.mark.parametrize("task_type", [TaskType.JAVLIBRARY_SYNC, TaskType.JAVLIBRARY_WANT, TaskType.ACTOR_PUSH])
@pytest.mark.parametrize(("offset", "revived"), [(-1, 1), (1, 0), (None, 0)])
@pytest.mark.asyncio
async def test_startup_requeues_account_writes_only_from_the_last_run(
    repo: Repository, board: AlertBoard, task_type: TaskType, offset: int | None, revived: int
) -> None:
    """``offset``: 上一次启动相对任务失败时刻差几小时; 空 = 没有记录."""
    task = await repo.create_task(task_type, {})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom: database is locked", task_ids=[task.id])
    since = None if offset is None else datetime.now(UTC) + timedelta(hours=offset)

    assert await revive_transient_failed(repo, (task_type,), HotSettings(), since) == revived

    [found] = await repo.list_tasks()
    assert found.status is (TaskStatus.QUEUED if revived else TaskStatus.FAILED)
    expected = [] if revived else [("revive_skipped_account", {"value": "1"})]
    assert [(alert.code, alert.params) for alert in board.items()] == expected


def test_boot_stamp_gives_back_the_previous_one(tmp_path: Path) -> None:
    first, second = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    assert swap_start_stamp(tmp_path, first) is None
    assert swap_start_stamp(tmp_path, second) == first
    (tmp_path / START_FILE).write_text("not json", encoding="utf-8")
    assert swap_start_stamp(tmp_path, second) is None


def test_boot_stamp_ignores_a_clock_that_went_backwards(tmp_path: Path) -> None:
    normal, later, slow = (datetime(2026, 1, day, tzinfo=UTC) for day in (5, 6, 2))
    swap_start_stamp(tmp_path, normal)
    assert swap_start_stamp(tmp_path, slow) is None  # 上一笔晚于这次
    assert swap_start_stamp(tmp_path, later) is None  # 上一笔早于再上一笔
    assert swap_start_stamp(tmp_path, later + timedelta(days=1)) == later


@pytest.mark.asyncio
async def test_failures_stamped_after_this_start_are_not_from_the_last_run(repo: Repository, board: AlertBoard) -> None:
    task = await repo.create_task(TaskType.ACTOR_PUSH, {})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom: database is locked", task_ids=[task.id])
    now = datetime.now(UTC)
    since, boot = now - timedelta(hours=2), now - timedelta(hours=1)  # 失败时刻在这次启动之后: 当时时钟走快了

    assert await revive_transient_failed(repo, (TaskType.ACTOR_PUSH,), HotSettings(), since, boot) == 0
    assert [alert.code for alert in board.items()] == ["revive_skipped_account"]


@pytest.mark.asyncio
async def test_a_held_account_write_is_never_requeued_later(repo: Repository, board: AlertBoard) -> None:
    task = await repo.create_task(TaskType.ACTOR_PUSH, {})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom: database is locked", task_ids=[task.id])
    now = datetime.now(UTC)
    since, boot = now - timedelta(hours=2), now - timedelta(hours=1)
    assert await revive_transient_failed(repo, (TaskType.ACTOR_PUSH,), HotSettings(), since, boot) == 0

    later = now + timedelta(hours=1)  # 之后某次启动: 按时间比它落在上次运行里
    assert await revive_transient_failed(repo, (TaskType.ACTOR_PUSH,), HotSettings(), boot, later) == 0

    [found] = await repo.list_tasks()
    assert found.status is TaskStatus.FAILED
