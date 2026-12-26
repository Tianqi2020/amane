"""(fork) 一条坏的定时任务停用并告警, 不挡后面的, 不留空组."""

from datetime import UTC, datetime, timedelta

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import Repository, RoutineType
from amane.scheduler.cron import CronScheduler


@pytest.mark.asyncio(loop_scope="function")
async def test_bad_schedule_is_disabled_and_others_run(repo: Repository) -> None:
    past = datetime.now(UTC) - timedelta(minutes=5)
    bad = await repo.create_schedule(cron="* * * * *", task_type=RoutineType.RESCRAPE, payload={"limit": "x"})
    good = await repo.create_schedule(cron="* * * * *", task_type=RoutineType.CLEANUP, payload={})
    for schedule in (bad, good):
        assert schedule.id is not None
        await repo.update_schedule(schedule.id, next_run=past)
    board = AlertBoard()
    failures.bind(board)
    try:
        await CronScheduler(repo)._tick()
    finally:
        failures.bind(None)
    after = {s.id: s for s in await repo.list_schedules()}
    assert after[bad.id].enabled is False and after[good.id].enabled is True
    assert len(board.items()) == 1
    groups = await repo.list_task_groups()
    assert len(groups[0] if isinstance(groups, tuple) else groups) == 1
