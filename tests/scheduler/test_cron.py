"""定时任务: 到期的 SEMANTIC_INDEX 例行提交对应任务, 载荷原样转换."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev_version import import_key, imported_at, load_state, update_state
from amane.db import RoutineType, TaskType
from amane.handlers import (
    ActorScrapePayload,
    PosterUpscalePayload,
    R18ImportPayload,
    SemanticIndexPayload,
    SeriesRefreshPayload,
)
from amane.scheduler import cron as cron_module
from amane.scheduler.cron import CronScheduler, routine_task

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_due_semantic_schedule_enqueues_index_task(repo: Repository) -> None:
    schedule = await repo.create_schedule(
        cron="0 3 * * *",
        task_type=RoutineType.SEMANTIC_INDEX,
        payload={"type": "semantic_index", "limit": 50, "force": True},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )
    assert schedule.id is not None

    await CronScheduler(repo)._tick()

    tasks = await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX])
    assert len(tasks) == 1
    payload = SemanticIndexPayload.model_validate(tasks[0].payload)
    assert (payload.limit, payload.force) == (50, True)
    updated = await repo.get_schedule(schedule.id)
    assert updated is not None and updated.last_run is not None


@pytest.mark.asyncio
async def test_future_semantic_schedule_stays_idle(repo: Repository) -> None:
    await repo.create_schedule(
        cron="0 3 * * *",
        task_type=RoutineType.SEMANTIC_INDEX,
        payload={"type": "semantic_index"},
        next_run=datetime.now(UTC) + timedelta(hours=1),
    )

    await CronScheduler(repo)._tick()

    assert await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"type": "series_refresh"},
            {
                "series_id": None,
                "catalog_id": None,
                "catalog_ids": [],
                "subscribed_only": False,
                "subscribe": False,
                "reclassify": False,
                "prune_links": False,
                "dry_run": False,
            },
        ),
        (
            {"type": "series_refresh", "catalog_id": 3},
            {
                "series_id": None,
                "catalog_id": 3,
                "catalog_ids": [],
                "subscribed_only": False,
                "subscribe": False,
                "reclassify": False,
                "prune_links": False,
                "dry_run": False,
            },
        ),
        (
            {"type": "series_refresh", "subscribed_only": True},
            {
                "series_id": None,
                "catalog_id": None,
                "catalog_ids": [],
                "subscribed_only": True,
                "subscribe": False,
                "reclassify": False,
                "prune_links": False,
                "dry_run": False,
            },
        ),
    ],
)
async def test_due_series_refresh_schedule_enqueues_task(repo: Repository, payload: dict, expected: dict) -> None:
    await repo.create_schedule(
        cron="0 4 * * 1",
        task_type=RoutineType.SERIES_REFRESH,
        payload=payload,
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )

    await CronScheduler(repo)._tick()

    tasks = await repo.list_tasks(task_types=[TaskType.SERIES_REFRESH])
    assert len(tasks) == 1
    assert SeriesRefreshPayload.model_validate(tasks[0].payload).model_dump() == expected


@pytest.mark.asyncio
async def test_due_poster_upscale_schedule_enqueues_task(repo: Repository) -> None:
    await repo.create_schedule(
        cron="0 5 * * *",
        task_type=RoutineType.POSTER_UPSCALE,
        payload={"type": "poster_upscale", "library_id": 2, "limit": 9, "force": True},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )

    await CronScheduler(repo)._tick()

    tasks = await repo.list_tasks(task_types=[TaskType.POSTER_UPSCALE])
    assert len(tasks) == 1
    assert PosterUpscalePayload.model_validate(tasks[0].payload).model_dump() == {
        "library_id": 2,
        "media_file_ids": None,
        "limit": 9,
        "window_start": None,
        "window_end": None,
        "deadline": None,
        "force": True,
    }


@pytest.mark.asyncio
async def test_due_actor_refresh_schedule_enqueues_check_tasks(repo: Repository) -> None:
    await repo.upsert_metadata(number="AR-1", actors=["Refresh"])
    await repo.create_schedule(
        cron="0 3 1 * *",
        task_type=RoutineType.ACTOR_REFRESH,
        payload={"type": "actor_refresh"},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )

    await CronScheduler(repo)._tick()

    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    assert len(tasks) == 1
    payload = ActorScrapePayload.model_validate(tasks[0].payload)
    assert payload.only_changed is True
    assert tasks[0].priority == -1


@pytest.mark.asyncio
async def test_disabled_actor_refresh_schedule_does_nothing(repo: Repository) -> None:
    await repo.upsert_metadata(number="AR-2", actors=["Refresh"])
    await repo.create_schedule(
        cron="0 3 1 * *",
        task_type=RoutineType.ACTOR_REFRESH,
        payload={"type": "actor_refresh"},
        enabled=False,
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )

    await CronScheduler(repo)._tick()

    assert await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == []


# -- (fork) r18 数据包的延时再查 ----------------------------------------------

_DUE = datetime(2026, 1, 8, 12, tzinfo=UTC)


def _late_scheduler(repo: Repository, data_dir: Path, now: datetime, **config: Any) -> CronScheduler:
    cfg = R18Config(**{"dsn": "postgresql://u@h/postgres", **config})
    return CronScheduler(repo, clock=lambda: now, r18=lambda: cfg, data_dir=data_dir)


async def _imports(repo: Repository) -> int:
    return len(await repo.list_tasks(task_types=[TaskType.R18_IMPORT]))


@pytest.mark.asyncio
async def test_late_retry_is_queued_once_when_due(repo: Repository, tmp_path: Path) -> None:
    update_state(tmp_path, late_retry={"dump_date": "d", "count": 0, "next_at": _DUE.isoformat()})

    await _late_scheduler(repo, tmp_path, _DUE - timedelta(minutes=1))._tick()
    await _late_scheduler(repo, tmp_path, _DUE, dsn=None)._tick()  # r18 没启用
    assert await _imports(repo) == 0

    scheduler = _late_scheduler(repo, tmp_path, _DUE)
    await scheduler._tick()
    await scheduler._tick()

    assert await _imports(repo) == 1
    assert load_state(tmp_path)["late_retry"] == {"dump_date": "d", "count": 0, "next_at": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [False, True])
async def test_late_retry_waits_for_a_queued_or_running_import(repo: Repository, tmp_path: Path, running: bool) -> None:
    await repo.create_task(TaskType.R18_IMPORT, R18ImportPayload())
    if running:
        assert await repo.claim_next_task() is not None
    update_state(tmp_path, late_retry={"dump_date": "d", "count": 0, "next_at": _DUE.isoformat()})

    await _late_scheduler(repo, tmp_path, _DUE)._tick()

    assert await _imports(repo) == 1 and load_state(tmp_path)["late_retry"]["next_at"] is not None


@pytest.mark.asyncio
async def test_unreadable_late_retry_leaves_other_schedules_alone(repo: Repository, tmp_path: Path) -> None:
    update_state(tmp_path, late_retry={"next_at": "not a time"})
    await repo.create_schedule(
        cron="0 3 * * *",
        task_type=RoutineType.SEMANTIC_INDEX,
        payload={"type": "semantic_index"},
        next_run=_DUE - timedelta(minutes=1),
    )
    await _late_scheduler(repo, tmp_path, _DUE)._tick()
    assert await _imports(repo) == 0
    assert len(await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX])) == 1


# -- (fork) 外部程序导入了库 ---------------------------------------------------

_RECORD = {"instance_id": "external-importer", "etag": "e1", "imported_at": _DUE, "filename": "dump.sql.gz"}


class _Record:
    def __init__(self, record: dict[str, Any] | None = _RECORD) -> None:
        self.record = record
        self.reads = 0

    async def __call__(self) -> dict[str, Any] | None:
        self.reads += 1
        return self.record


def _external_scheduler(
    repo: Repository, data_dir: Path, now: datetime, record: _Record, **config: Any
) -> CronScheduler:
    cfg = R18Config(**{"dsn": "postgresql://u@h/postgres", **config})
    return CronScheduler(repo, clock=lambda: now, r18=lambda: cfg, data_dir=data_dir, r18_record=record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [{"dsn": None}, {"download_url": "https://x.test/latest"}, {"external_check_hours": 0}],
    ids=["disabled", "own_download", "switched_off"],
)
async def test_external_import_check_does_nothing_unless_it_applies(
    repo: Repository, tmp_path: Path, config: dict[str, Any]
) -> None:
    record = _Record()
    await _external_scheduler(repo, tmp_path, _DUE, record, **config)._tick()
    assert record.reads == 0 and await _imports(repo) == 0


@pytest.mark.asyncio
async def test_a_new_external_import_is_queued_once(repo: Repository, tmp_path: Path) -> None:
    record = _Record()
    scheduler = _external_scheduler(repo, tmp_path, _DUE, record)
    await scheduler._tick()
    await scheduler._tick()

    assert record.reads == 1 and await _imports(repo) == 1
    assert load_state(tmp_path)["external_probe_at"] == _DUE.isoformat()
    assert imported_at(tmp_path) is None  # 只读过记录不算导入过


@pytest.mark.asyncio
async def test_external_import_check_waits_for_the_interval(repo: Repository, tmp_path: Path) -> None:
    update_state(tmp_path, external_probe_at=_DUE.isoformat())
    record = _Record()
    await _external_scheduler(repo, tmp_path, _DUE + timedelta(hours=5), record, external_check_hours=6)._tick()
    assert record.reads == 0
    await _external_scheduler(repo, tmp_path, _DUE + timedelta(hours=6), record, external_check_hours=6)._tick()
    assert record.reads == 1 and await _imports(repo) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [None, {**_RECORD, "instance_id": "mine"}], ids=["unreadable", "own_import"])
async def test_nothing_is_queued_without_an_external_import(
    repo: Repository, tmp_path: Path, record: dict[str, Any] | None
) -> None:
    (tmp_path / "r18_instance_id").write_bytes(b"mine")
    await _external_scheduler(repo, tmp_path, _DUE, _Record(record))._tick()
    assert await _imports(repo) == 0 and load_state(tmp_path)["external_probe_at"] == _DUE.isoformat()


@pytest.mark.asyncio
async def test_a_checked_external_import_is_not_queued_again(repo: Repository, tmp_path: Path) -> None:
    update_state(tmp_path, external={"seen": import_key("e1", _DUE, "dump.sql.gz")})
    await _external_scheduler(repo, tmp_path, _DUE, _Record())._tick()
    assert await _imports(repo) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [False, True])
async def test_external_import_check_leaves_an_active_import_alone(
    repo: Repository, tmp_path: Path, running: bool
) -> None:
    await repo.create_task(TaskType.R18_IMPORT, R18ImportPayload())
    if running:
        assert await repo.claim_next_task() is not None
    record = _Record()
    await _external_scheduler(repo, tmp_path, _DUE, record)._tick()
    assert await _imports(repo) == 1 and record.reads == 0
    assert "external_probe_at" not in load_state(tmp_path)


@pytest.mark.asyncio
async def test_external_import_check_is_retried_when_the_task_cannot_be_created(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = (_DUE - timedelta(days=3)).isoformat()
    update_state(tmp_path, external_probe_at=earlier)
    scheduler = _external_scheduler(repo, tmp_path, _DUE, _Record())
    with monkeypatch.context() as broken:
        broken.setattr(repo, "create_task_in_new_group", AsyncMock(side_effect=RuntimeError("busy")))
        await scheduler._tick()
    assert load_state(tmp_path)["external_probe_at"] == earlier

    await scheduler._tick()
    assert await _imports(repo) == 1


def test_a_schedule_only_carries_force_into_the_import(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork)
    warned = MagicMock()
    monkeypatch.setattr(cron_module.logger, "warning", warned)

    task_type, payload = routine_task(
        RoutineType.R18_IMPORT, {"force": True, "import_now": True, "allow_lost_hits": True}
    )

    assert task_type is TaskType.R18_IMPORT
    assert payload == R18ImportPayload(force=True)
    assert warned.call_args.kwargs["keys"] == ["import_now", "allow_lost_hits"]
    warned.reset_mock()
    assert routine_task(RoutineType.R18_IMPORT, {})[1] == R18ImportPayload()
    warned.assert_not_called()
