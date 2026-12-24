"""定时任务: 到期的 SEMANTIC_INDEX 例行提交对应任务, 载荷原样转换."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db import RoutineType, TaskType
from amane.handlers import ActorScrapePayload, PosterUpscalePayload, SemanticIndexPayload, SeriesRefreshPayload
from amane.scheduler.cron import CronScheduler

if TYPE_CHECKING:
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
