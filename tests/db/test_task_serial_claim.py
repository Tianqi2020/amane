"""同一个库的刷新 (REFRESH) 不同时跑 (台账 Q195): 前一个在跑时后一个留在队列, 不挡别的库和别的任务."""

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlmodel import col, select

from amane.db.models import Task, TaskStatus, TaskType
from amane.db.repos.post_batch_dedup import _any_active_query
from amane.db.repos.tasks import _SERIAL_FIELDS, _serial_conflict
from amane.db.repository import Repository
from tests.schema_template import copy_schema

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _refresh(library_id: object, *, scrape: bool = False) -> dict[str, object]:
    return {"library_id": library_id, "path": "/lib", "scrape": ["metadata"] if scrape else []}


@pytest.mark.parametrize(
    ("second_library", "other_type_queued", "expect"),
    [
        pytest.param(4, False, None, id="same-library-waits"),
        pytest.param(5, False, "refresh", id="other-library-runs"),
        pytest.param(4, True, "scrape", id="other-type-not-blocked"),
    ],
)
async def test_same_library_refresh_waits(
    repo: Repository, second_library: int, other_type_queued: bool, expect: str | None
) -> None:
    first = await repo.create_task(TaskType.REFRESH, _refresh(4))
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == first.id
    second = await repo.create_task(TaskType.REFRESH, _refresh(second_library, scrape=True))
    if other_type_queued:
        await repo.create_task(TaskType.SCRAPE, {})
    nxt = await repo.claim_next_task()
    if expect is None:
        assert nxt is None
        row = await repo.get_task(second.id or 0)
        assert row is not None and row.status is TaskStatus.QUEUED
    else:
        assert nxt is not None and nxt.type.value == expect


async def test_queued_refresh_runs_after_first_finishes(repo: Repository) -> None:
    first = await repo.create_task(TaskType.REFRESH, _refresh(4))
    await repo.claim_next_task()
    second = await repo.create_task(TaskType.REFRESH, _refresh(4, scrape=True))
    assert await repo.claim_next_task() is None
    assert first.id is not None and await repo.complete_task(first.id)
    nxt = await repo.claim_next_task()
    assert nxt is not None and nxt.id == second.id
    # 两次刷新各跑各的: 后一个的选项原样保留.
    assert nxt.payload == _refresh(4, scrape=True)


async def test_excluded_refresh_type_skips_serial_check(repo: Repository) -> None:
    await repo.create_task(TaskType.REFRESH, _refresh(4))
    await repo.claim_next_task()
    await repo.create_task(TaskType.REFRESH, _refresh(4))
    assert await repo.claim_next_task(exclude_types=[TaskType.REFRESH]) is None


@pytest.mark.parametrize(
    ("running_payload", "queued_payload", "claimed"),
    [
        pytest.param({"kind": "series"}, {"kind": "series"}, False, id="same-key-waits"),
        pytest.param({"kind": "series"}, {"kind": "maker"}, True, id="other-key-runs"),
        pytest.param({"kind": "series"}, {}, True, id="queued-without-key-runs"),
        pytest.param({}, {"kind": "series"}, True, id="running-without-key-blocks-nothing"),
        pytest.param({"kind": None}, {"kind": None}, True, id="null-keys-never-match"),
    ],
)
async def test_serial_key_matching(
    repo: Repository, running_payload: dict[str, object], queued_payload: dict[str, object], claimed: bool
) -> None:
    """键缺失 / 为 null 的任务不挡别人也不被挡 (``IN`` 遇到 NULL 得 NULL, 取反后不能把候选误挡在队列里)."""
    await repo.create_task(TaskType.FACET_DEDUP, running_payload)
    assert await repo.claim_next_task() is not None
    queued = await repo.create_task(TaskType.FACET_DEDUP, queued_payload)
    nxt = await repo.claim_next_task()
    assert (nxt is not None and nxt.id == queued.id) is claimed
    if not claimed:
        row = await repo.get_task(queued.id or 0)
        assert row is not None and row.status is TaskStatus.QUEUED


def test_serial_check_is_not_per_candidate_under_skewed_stats(tmp_path: Path) -> None:
    """统计显示按 type 更有选择性时 (开发版启动刷新后的样子), 串行检查也不能变成每个候选扫一遍同类型历史行的相关子查询."""
    db_path = tmp_path / "amane.db"
    copy_schema(db_path)
    query = select(col(Task.id)).where(col(Task.status) == TaskStatus.QUEUED)
    for serial_type, field in _SERIAL_FIELDS.items():
        query = query.where(~_serial_conflict(serial_type, field))
    sql = str(query.compile(dialect=sqlite_dialect.dialect(), compile_kwargs={"literal_binds": True}))
    with sqlite3.connect(db_path) as conn:
        conn.execute("ANALYZE")
        conn.execute("DELETE FROM sqlite_stat1 WHERE tbl = 'tasks'")
        conn.executemany(
            "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES ('tasks', ?, ?)",
            [("ix_tasks_status", "4170 1612"), ("ix_tasks_type", "4170 1001")],
        )
        conn.commit()
    with sqlite3.connect(db_path) as conn:
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    assert plan and not [step for step in plan if "CORRELATED" in step], plan


@pytest.mark.parametrize("history", [2_000, 40_000])
def test_running_and_active_checks_skip_the_type_index(tmp_path: Path, history: int) -> None:
    """(fork, Q44) 历史行很多、排队里有演员任务时, 串行检查与「还有没有在跑」都按状态找, 不把同类型历史行读一遍."""
    db_path = tmp_path / "amane.db"
    copy_schema(db_path)
    claim = select(col(Task.id)).where(col(Task.status) == TaskStatus.QUEUED)
    for serial_type, field in _SERIAL_FIELDS.items():
        claim = claim.where(~_serial_conflict(serial_type, field))
    active = _any_active_query([TaskType.ACTOR_SCRAPE, TaskType.SCRAPE])
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO tasks (type, status, priority, retries, payload, created_at) "
            "VALUES ('ACTOR_SCRAPE', ?, 0, 0, '{}', '2026-01-01')",
            [("DONE",)] * history + [("QUEUED",)] * 50,
        )
        conn.execute("ANALYZE")
        # 按类型看更有选择性的统计 (开发版启动时采样刷新后出现过), 规划器据此会挑 ix_tasks_type.
        conn.execute("DELETE FROM sqlite_stat1 WHERE tbl = 'tasks'")
        conn.executemany(
            "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES ('tasks', ?, ?)",
            [("ix_tasks_status", f"{history} {history // 4}"), ("ix_tasks_type", f"{history} 10")],
        )
        conn.commit()
    for query in (claim, active):
        sql = str(query.compile(dialect=sqlite_dialect.dialect(), compile_kwargs={"literal_binds": True}))
        with sqlite3.connect(db_path) as conn:
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
        assert plan and not [step for step in plan if "ix_tasks_type" in step], plan
