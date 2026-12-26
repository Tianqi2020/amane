"""任务号只增不复用, 按任务号找记录时不认同号旧任务留下的."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlmodel import SQLModel

from amane.db.models import FacetFilmRule, FacetKind, FacetRuleChange, Task, TaskType
from amane.db.repos.rescue_failures import rescue_failed_clause
from amane.db.rescue_failure_models import RescueFailure
from amane.db.review_rejudge_models import ReviewRejudgeLog
from amane.db.task_ids import max_task_id_in_side_databases

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _new_task(repo: Repository, name: str = "x") -> int:
    task = await repo.create_task(TaskType.FACET_NAMES_SYNC, {"name": name})
    assert task.id is not None
    return task.id


@pytest.mark.asyncio
async def test_ids_keep_growing_after_records_are_deleted(repo: Repository) -> None:
    ids = [await _new_task(repo, str(i)) for i in range(3)]
    assert await repo.delete_tasks(ids) == 3
    assert await _new_task(repo) > ids[-1]


@pytest.mark.asyncio
async def test_concurrent_creation_never_reuses_an_id(repo: Repository) -> None:
    ids = await asyncio.gather(*(_new_task(repo, str(i)) for i in range(20)))
    assert len(set(ids)) == 20


@pytest.mark.asyncio
async def test_older_records_under_the_same_id_are_ignored(repo: Repository) -> None:
    task_id = await _new_task(repo)
    old = datetime.now(UTC) - timedelta(days=3)
    async with repo._write_session() as session:
        for created, reason in ((old, "old"), (datetime.now(UTC), "new")):
            session.add(
                ReviewRejudgeLog(
                    task_id=task_id,
                    kind="nfo_value",
                    row_table="nfo_field_reviews",
                    row_id=1 if reason == "old" else 2,
                    outcome="withdraw",
                    reason=reason,
                    created_at=created,
                )
            )
        session.add(RescueFailure(metadata_id=1, site="a", status="failed", task_id=task_id, last_failed_at=old))
        session.add(
            FacetRuleChange(task_id=task_id, kind=FacetKind.STUDIO, source_name="a", change="run", created_at=old)
        )
        session.add(
            FacetFilmRule(
                kind=FacetKind.STUDIO, metadata_id=1, source_name="a", target_name="A", task_id=task_id, created_at=old
            )
        )
        await session.commit()

    assert await repo.list_rule_changes(FacetKind.STUDIO, task_id) == []
    assert await repo.film_rules_of_task(FacetKind.STUDIO, task_id) == []
    assert await repo.revert_film_rules(FacetKind.STUDIO, task_id, apply=False) == (0, 0, 0)
    # 这次任务改写了旧结论: 算它的, 可以撤回
    assert await repo.upsert_film_rules(FacetKind.STUDIO, [(1, "a", "B")], task_id=task_id) == 1
    assert [r.target_name for r in await repo.film_rules_of_task(FacetKind.STUDIO, task_id)] == ["B"]

    logs, total = await repo.list_rejudge_log(task_id=task_id)
    assert (total, [log.reason for log in logs]) == (1, ["new"])
    assert list(await repo.rejudge_done_rows(task_id)) == [("nfo_value", 2)]
    assert await repo.rescue_failed_task_ids([task_id]) == set()
    assert await repo.unresolved_rescue_failures_for_task(task_id) == []
    assert await repo.rescue_failure_count_for_task(task_id) == 0
    # 任务记录删掉以后没有创建时间可比, 仍能按任务号找到全部
    await repo.delete_tasks([task_id])
    assert (await repo.list_rejudge_log(task_id=task_id))[1] == 2


@pytest.mark.asyncio
async def test_startup_raises_the_floor_from_logs_and_side_databases(repo: Repository, tmp_path: Path) -> None:
    data_dir, log_dir = tmp_path / "data", tmp_path / "logs"
    (log_dir / "tasks" / "task-500").mkdir(parents=True)
    data_dir.mkdir()
    conn = sqlite3.connect(data_dir / "sources.db")
    conn.execute("CREATE TABLE snapshots (task_id INTEGER)")
    conn.execute("INSERT INTO snapshots VALUES (900)")
    conn.commit()
    conn.close()

    await repo.seed_task_id_floor(data_dir, log_dir)
    first = await _new_task(repo)
    assert first == 901

    (log_dir / "tasks" / "task-2000").mkdir()  # 日志目录每次启动都看
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "y") == 2001


def _side_database(path: Path, *task_ids: int) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS snapshots (task_id INTEGER)")
        conn.executemany("INSERT INTO snapshots VALUES (?)", [(i,) for i in task_ids])
        conn.commit()


def _rewind_counter(data_dir: Path, db_path: Path) -> None:
    """主库从较早的备份恢复: 计数倒退, 数据目录里的别的文件还是新的."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM tasks")
        conn.execute("UPDATE task_id_counter SET last = 0")
        conn.commit()


@pytest.mark.asyncio
async def test_counter_does_not_go_back_when_the_main_database_is_restored(repo: Repository, tmp_path: Path) -> None:
    data_dir, log_dir = tmp_path / "data", tmp_path / "logs"
    data_dir.mkdir()
    db_path = Path(repo._engine.url.database or "")
    await repo.seed_task_id_floor(data_dir, log_dir)
    _side_database(data_dir / "sources.db", 700)  # 记号文件写过之后别的库又记了更大的号
    _rewind_counter(data_dir, db_path)
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "a") == 701

    await repo.save_task_id_floor()  # 关停时记下
    (data_dir / "sources.db").unlink()
    _rewind_counter(data_dir, db_path)
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "b") == 702


@pytest.mark.asyncio
async def test_side_databases_are_scanned_whole_without_a_floor_file(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.db.task_ids._TAIL_ROWS", 2)
    data_dir, log_dir = tmp_path / "data", tmp_path / "logs"
    data_dir.mkdir()
    _side_database(data_dir / "sources.db", 800, 1, 2)
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "a") == 801
    (data_dir / "task-id-floor.json").write_text("{坏", encoding="utf-8")
    _side_database(data_dir / "lineage.db", 900, 1, 2)
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "b") == 901


def test_rescue_badge_clause_is_not_evaluated_per_task_row() -> None:
    """``rescue_failures.task_id`` 没索引: 与外层相关的子查询会按任务行数乘失败行数扫."""
    query = select(func.count()).select_from(Task).where(rescue_failed_clause())
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with engine.connect() as conn:
        plan = conn.execute(text(f"EXPLAIN QUERY PLAN {query.compile(engine)}")).all()
    engine.dispose()
    assert not any("CORRELATED" in str(row) for row in plan), plan


@pytest.mark.asyncio
async def test_unreadable_log_directory_and_absurd_numbers_are_ignored(repo: Repository, tmp_path: Path) -> None:
    data_dir, log_dir = tmp_path / "data", tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()
    (log_dir / "tasks").write_text("不是目录", encoding="utf-8")
    _side_database(data_dir / "sources.db", 40, 20_261_225_130_000, 10**18)
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "a") == 41

    (log_dir / "tasks").unlink()
    (log_dir / "tasks" / "task-20261225130000").mkdir(parents=True)
    (log_dir / "tasks" / f"task-{10**30}").mkdir()
    (data_dir / "task-id-floor.json").write_text('{"last": 20261225130000, "scanned": []}', encoding="utf-8")
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo, "b") == 42


@pytest.mark.asyncio
async def test_one_unreadable_side_database_does_not_cause_the_others_to_be_rescanned(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.db.task_ids._TAIL_ROWS", 2)
    data_dir, log_dir = tmp_path / "data", tmp_path / "logs"
    data_dir.mkdir()
    _side_database(data_dir / "sources.db", 10, 1, 2)
    (data_dir / "broken.db").write_text("这不是数据库" * 100, encoding="utf-8")
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert json.loads((data_dir / "task-id-floor.json").read_text(encoding="utf-8"))["scanned"] == ["sources.db"]

    with closing(sqlite3.connect(data_dir / "sources.db")) as conn:  # 大号不在最新一段里: 整表重扫才看得到
        conn.execute("INSERT INTO snapshots (rowid, task_id) VALUES (-1, 5000)")
        conn.commit()
    await repo.seed_task_id_floor(data_dir, log_dir)
    assert await _new_task(repo) == 11


def test_a_locked_side_database_is_given_up_quickly(tmp_path: Path) -> None:
    _side_database(tmp_path / "sources.db", 10)
    with closing(sqlite3.connect(tmp_path / "sources.db", isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        assert max_task_id_in_side_databases(tmp_path, set()) == (0, set())
    assert time.monotonic() - started < 5
