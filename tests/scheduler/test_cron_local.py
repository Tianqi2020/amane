"""定时任务 cron 口径 (本机时间 / UTC) 与停用后重新启用."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from amane.db import RoutineType, Schedule, TaskType
from amane.scheduler.cron import CronScheduler, edit_updates, next_run_after

if TYPE_CHECKING:
    from amane.db.repository import Repository

HALIFAX = ZoneInfo("America/Halifax")


@pytest.mark.parametrize(
    ("now_utc", "expected_utc"),
    [
        # 夏令时开始前 (UTC-4): 本地 04:00 = 08:00 UTC.
        (datetime(2026, 3, 6, 12, 0, tzinfo=UTC), datetime(2026, 3, 7, 8, 0, tzinfo=UTC)),
        # 2026-03-08 切换为 UTC-3: 当天及之后本地 04:00 = 07:00 UTC.
        (datetime(2026, 3, 7, 12, 0, tzinfo=UTC), datetime(2026, 3, 8, 7, 0, tzinfo=UTC)),
        (datetime(2026, 3, 8, 12, 0, tzinfo=UTC), datetime(2026, 3, 9, 7, 0, tzinfo=UTC)),
        # 2026-11-01 切回 UTC-4: 当天及之后本地 04:00 = 08:00 UTC.
        (datetime(2026, 10, 31, 12, 0, tzinfo=UTC), datetime(2026, 11, 1, 8, 0, tzinfo=UTC)),
        (datetime(2026, 11, 1, 12, 0, tzinfo=UTC), datetime(2026, 11, 2, 8, 0, tzinfo=UTC)),
    ],
)
def test_local_cron_keeps_local_wall_clock_across_dst(now_utc: datetime, expected_utc: datetime) -> None:
    result = next_run_after("0 4 * * *", True, now_utc, HALIFAX)
    assert result == expected_utc
    assert result.utcoffset() == timedelta(0)
    local = result.astimezone(HALIFAX)
    assert (local.hour, local.minute) == (4, 0)


def test_utc_cron_ignores_local_timezone() -> None:
    now = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    assert next_run_after("0 2 * * *", False, now, HALIFAX) == datetime(2026, 3, 8, 2, 0, tzinfo=UTC)
    assert next_run_after("0 2 * * *", False, datetime(2026, 3, 8, 12, 0, tzinfo=UTC), HALIFAX) == datetime(
        2026, 3, 9, 2, 0, tzinfo=UTC
    )


def test_local_cron_nonexistent_time_still_resolves() -> None:
    # 夏令时开始当天本地 02:30 不存在, 仍得到当天的某个有效时刻, 不抛错也不跳过整天.
    now = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    result = next_run_after("30 2 * * *", True, now, HALIFAX)
    assert datetime(2026, 3, 8, 5, 0, tzinfo=UTC) <= result <= datetime(2026, 3, 8, 7, 30, tzinfo=UTC)


def test_system_local_timezone_is_used_when_not_injected() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    result = next_run_after("0 2 * * *", True, now)
    local = result.astimezone()
    assert (local.hour, local.minute) == (2, 0)
    assert result > now


@pytest.mark.asyncio
async def test_reenabled_schedule_recomputes_next_run_and_does_not_fire(repo: Repository) -> None:
    stale = datetime.now(UTC) - timedelta(days=3)
    schedule = await repo.create_schedule(
        cron="0 3 * * *",
        task_type=RoutineType.CLEANUP,
        payload={"type": "cleanup"},
        enabled=False,
        next_run=stale,
    )
    assert schedule.id is not None

    # 停用期间 tick 什么也不做.
    await CronScheduler(repo)._tick()
    assert await repo.list_tasks(task_types=[TaskType.CLEANUP]) == []

    now = datetime.now(UTC)
    updates = edit_updates(schedule, {"enabled": True}, now)
    next_run = updates.get("next_run")
    assert next_run is not None and next_run > now
    await repo.update_schedule(schedule.id, **updates)

    await CronScheduler(repo)._tick()
    assert await repo.list_tasks(task_types=[TaskType.CLEANUP]) == []


def test_edit_updates_rules() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    legacy = Schedule(cron="0 3 * * *", cron_local=False, task_type=RoutineType.CLEANUP, enabled=False)
    # 仅改名称: 不动 next_run 与口径.
    assert edit_updates(legacy, {"name": "x"}, now) == {"name": "x"}
    # 已启用再次"启用": 不重算.
    assert "next_run" not in edit_updates(legacy.model_copy(update={"enabled": True}), {"enabled": True}, now)
    # 重新启用旧行: 保持 UTC 口径重算.
    re_enabled = edit_updates(legacy, {"enabled": True}, now)
    assert re_enabled.get("next_run") == datetime(2026, 6, 2, 3, 0, tzinfo=UTC)
    assert "cron_local" not in re_enabled
    # 修改 cron: 口径置真并重算.
    changed = edit_updates(legacy, {"cron": "0 4 * * *"}, now)
    assert changed.get("cron_local") is True
    assert changed.get("next_run") == next_run_after("0 4 * * *", True, now)


@pytest.mark.asyncio
async def test_due_legacy_utc_schedule_advances_in_utc(repo: Repository) -> None:
    schedule = await repo.create_schedule(
        cron="0 3 * * *",
        cron_local=False,
        task_type=RoutineType.CLEANUP,
        payload={"type": "cleanup"},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )
    assert schedule.id is not None
    await CronScheduler(repo)._tick()
    updated = await repo.get_schedule(schedule.id)
    assert updated is not None and updated.next_run is not None
    assert (updated.next_run.hour, updated.next_run.minute) == (3, 0)


def test_local_cron_in_repeated_fall_back_hour_is_after_now() -> None:
    """夏令时回拨 (2026-11-01 02:00 ADT → 01:00 AST): 本地 01:00-02:00 出现两遍, 第二遍里的下次时间不得早于 now (Q59)."""
    # 第二遍 01:10 AST = 05:10 UTC; 01:30 第一遍 (04:30 UTC) 已过.
    now = datetime(2026, 11, 1, 5, 10, tzinfo=UTC)
    result = next_run_after("30 1 * * *", True, now, HALIFAX)
    assert result > now
    assert result == datetime(2026, 11, 2, 5, 30, tzinfo=UTC)  # 次日 01:30 AST
    # 第一遍里还没到的 01:30 照常触发.
    assert next_run_after("30 1 * * *", True, datetime(2026, 11, 1, 4, 10, tzinfo=UTC), HALIFAX) == datetime(
        2026, 11, 1, 4, 30, tzinfo=UTC
    )
    # 每分钟的 cron 在重复的一小时里也只往后走.
    minutely = next_run_after("* * * * *", True, now, HALIFAX)
    assert minutely > now and minutely - now <= timedelta(hours=1)


def test_local_cron_in_spring_gap_is_deterministic() -> None:
    """春季跳过的本地 02:00-03:00 (2026-03-08): 02:30 按跳变前偏移 (AST) 解析为 06:30 UTC, 即 ADT 03:30; 当天只触发一次."""
    before = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    fired = next_run_after("30 2 * * *", True, before, HALIFAX)
    assert fired == datetime(2026, 3, 8, 6, 30, tzinfo=UTC)
    assert next_run_after("30 2 * * *", True, fired, HALIFAX) == datetime(2026, 3, 9, 5, 30, tzinfo=UTC)


@pytest.mark.asyncio
async def test_tick_fires_once_in_repeated_fall_back_hour(repo: Repository) -> None:
    schedule = await repo.create_schedule(
        cron="30 1 * * *",
        cron_local=True,
        task_type=RoutineType.CLEANUP,
        payload={"type": "cleanup"},
        next_run=datetime(2026, 11, 1, 4, 30, tzinfo=UTC),
    )
    assert schedule.id is not None
    clock = [datetime(2026, 11, 1, 4, 31, tzinfo=UTC)]  # 第一遍 01:31 ADT: 到期触发
    scheduler = CronScheduler(repo, clock=lambda: clock[0], tz=HALIFAX)
    await scheduler._tick()
    assert len(await repo.list_tasks(task_types=[TaskType.CLEANUP])) == 1
    for minute in (10, 11, 40):  # 第二遍 01:xx AST 每分钟的检查都不再触发
        clock[0] = datetime(2026, 11, 1, 5, minute, tzinfo=UTC)
        await scheduler._tick()
    assert len(await repo.list_tasks(task_types=[TaskType.CLEANUP])) == 1
