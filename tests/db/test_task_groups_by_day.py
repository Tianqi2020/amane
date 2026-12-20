"""零散任务按本地日期分组: 隔天新开一组; 系统自动排的任务归「系统任务」当天组; 空组可清理; 迁移把存量常驻组拆到各天."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from amane.db.models import TaskGroupKind, TaskType
from amane.db.task_group_context import as_system_origin
from tests.helpers import alembic_config

if TYPE_CHECKING:
    from amane.db.repository import Repository

_TZ = timezone(timedelta(hours=-4))


def _freeze(monkeypatch: pytest.MonkeyPatch, *stamps: datetime) -> list[datetime]:
    """把「本地现在」换成可改的一个时刻 (列表里放一个元素, 测试里改它来换天)."""
    now = [stamps[0]]
    monkeypatch.setattr("amane.db.repos.tasks._local_now", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_loose_tasks_share_a_group_per_local_day(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    now = _freeze(monkeypatch, datetime(2026, 12, 19, 9, 0, tzinfo=_TZ))
    a = await repo.create_task(TaskType.CLEANUP, {})
    b = await repo.create_task(TaskType.CLEANUP, {})
    assert a.group_id == b.group_id
    group = await repo.get_task_group(a.group_id or 0)
    assert group is not None
    assert group.kind is TaskGroupKind.LOOSE
    assert group.params == {"day": "2026-12-19"}
    assert group.title == "12-19"

    now[0] = datetime(2026, 12, 20, 0, 5, tzinfo=_TZ)  # 隔天: 新开一组
    c = await repo.create_task(TaskType.CLEANUP, {})
    assert c.group_id != a.group_id
    next_group = await repo.get_task_group(c.group_id or 0)
    assert next_group is not None and next_group.params == {"day": "2026-12-20"}


@pytest.mark.asyncio
async def test_system_origin_goes_to_the_system_group_not_loose(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, datetime(2026, 12, 19, 9, 0, tzinfo=_TZ))
    manual = await repo.create_task(TaskType.CLEANUP, {})
    with as_system_origin():
        auto = await repo.create_task(TaskType.CLEANUP, {})
        again = await repo.create_task(TaskType.CLEANUP, {})
    assert auto.group_id == again.group_id
    assert auto.group_id != manual.group_id
    system = await repo.get_task_group(auto.group_id or 0)
    assert system is not None and system.kind is TaskGroupKind.SYSTEM and system.params == {"day": "2026-12-19"}


@pytest.mark.asyncio
async def test_performer_flag_recompute_is_a_system_task(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze(monkeypatch, datetime(2026, 12, 19, 9, 0, tzinfo=_TZ))
    group_id = await repo.queue_performer_flag_recompute()
    assert group_id is not None
    group = await repo.get_task_group(group_id)
    assert group is not None and group.kind is TaskGroupKind.SYSTEM


@pytest.mark.asyncio
async def test_old_day_groups_can_be_pruned_once_empty(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    now = _freeze(monkeypatch, datetime(2026, 12, 18, 9, 0, tzinfo=_TZ))
    old = await repo.create_task(TaskType.CLEANUP, {})
    now[0] = datetime(2026, 12, 19, 9, 0, tzinfo=_TZ)
    new = await repo.create_task(TaskType.CLEANUP, {})
    assert old.group_id != new.group_id
    await repo.delete_tasks([old.id or 0])
    assert await repo.prune_empty_task_groups([old.group_id or 0]) == 1
    assert await repo.get_task_group(old.group_id or 0) is None
    assert await repo.get_task_group(new.group_id or 0) is not None


@pytest.mark.asyncio
async def test_new_task_after_the_day_group_was_removed_recreates_it(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, datetime(2026, 12, 19, 9, 0, tzinfo=_TZ))
    first = await repo.create_task(TaskType.CLEANUP, {})
    await repo.delete_tasks([first.id or 0])
    await repo.prune_empty_task_groups([first.group_id or 0])
    second = await repo.create_task(TaskType.CLEANUP, {})
    group = await repo.get_task_group(second.group_id or 0)
    assert group is not None and group.params == {"day": "2026-12-19"}


_BEFORE = "b7cdf2d06e6f"
_TARGET = "a3f5c8e1d2b4"


def _insert(conn, task_type: str, status: str, created: str, group_id: int) -> int:  # type: ignore[no-untyped-def]
    return int(
        conn.execute(
            text(
                "INSERT INTO tasks (type, status, payload, retries, priority, created_at, group_id) "
                f"VALUES ('{task_type}', '{status}', '{{}}', 0, 0, '{created}', {group_id})"
            )
        ).lastrowid
        or 0
    )


def test_migration_splits_the_resident_group_by_local_day(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, _BEFORE)
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        legacy = int(conn.execute(text("SELECT id FROM task_groups WHERE kind = 'LOOSE'")).scalar_one())
        # 本机时区下的日期 = UTC 时刻转本地; 用两个相隔 3 天的时刻, 不论时区都落在不同日期.
        early = _insert(conn, "SCRAPE", "DONE", "2026-12-15 12:00:00.000000", legacy)
        later = _insert(conn, "SCRAPE", "QUEUED", "2026-12-18 12:00:00.000000", legacy)
        flag = _insert(conn, "PERFORMER_FLAG_RECOMPUTE", "DONE", "2026-12-18 12:30:00.000000", legacy)
    command.upgrade(cfg, _TARGET)
    with engine.connect() as conn:
        rows = {
            int(task_id): int(group_id) for task_id, group_id in conn.execute(text("SELECT id, group_id FROM tasks"))
        }
        groups = {
            int(gid): (kind, status, day)
            for gid, kind, status, day in conn.execute(
                text("SELECT id, kind, status, json_extract(params, '$.day') FROM task_groups")
            )
        }
    assert legacy not in groups  # 常驻组拆空后删掉
    assert len({rows[early], rows[later], rows[flag]}) == 3
    assert groups[rows[early]][0] == "LOOSE" and groups[rows[early]][1] == "FINISHED"
    assert groups[rows[later]][0] == "LOOSE" and groups[rows[later]][1] == "ACTIVE"  # 还有排队的任务
    assert groups[rows[flag]][0] == "SYSTEM"
    assert groups[rows[early]][2] < groups[rows[later]][2]
    engine.dispose()


def test_migration_downgrade_merges_back(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, _BEFORE)
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        legacy = int(conn.execute(text("SELECT id FROM task_groups WHERE kind = 'LOOSE'")).scalar_one())
        _insert(conn, "SCRAPE", "DONE", "2026-12-15 12:00:00.000000", legacy)
        _insert(conn, "PERFORMER_FLAG_RECOMPUTE", "DONE", "2026-12-18 12:30:00.000000", legacy)
    command.upgrade(cfg, _TARGET)
    command.downgrade(cfg, _BEFORE)
    with engine.connect() as conn:
        kinds = [row[0] for row in conn.execute(text("SELECT kind FROM task_groups"))]
        distinct = {row[0] for row in conn.execute(text("SELECT group_id FROM tasks"))}
    assert kinds == ["LOOSE"]
    assert len(distinct) == 1
    engine.dispose()
