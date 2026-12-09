"""迁移: task_groups 与 tasks.group_id; 存量任务回填到「历史任务」组."""

import time
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, text
from sqlmodel import Session, select

from amane.db.models import TaskGroup, TaskGroupKind, TaskGroupStatus
from tests.helpers import alembic_config

_PREVIOUS = "4898f6ec5482"
_TARGET = "06c77c47af29"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _insert_task(conn: Connection, status: str, task_id: int | None = None) -> int:
    cols = "type, status, payload, retries, priority, created_at"
    vals = f"'SCRAPE', '{status}', '{{}}', 0, 0, CURRENT_TIMESTAMP"
    if task_id is not None:
        cols, vals = "id, " + cols, f"{task_id}, " + vals
    return int(conn.execute(text(f"INSERT INTO tasks ({cols}) VALUES ({vals})")).lastrowid or 0)


def test_backfill_into_history_group(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        ids = [_insert_task(conn, "DONE"), _insert_task(conn, "FAILED"), _insert_task(conn, "QUEUED")]
        # 跨过多个回填区间的稀疏大 id.
        ids.append(_insert_task(conn, "DONE", task_id=12_345))

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        assert {row[1] for row in conn.execute(text("PRAGMA table_info(tasks)"))} >= {"group_id"}
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(tasks)"))}
        assert {"ix_tasks_group_id", "ix_tasks_group_status_finished"} <= indexes
        groups = {gid for (gid,) in conn.execute(text("SELECT DISTINCT group_id FROM tasks"))}
        assert len(groups) == 1 and None not in groups

    # 经 ORM 读回: 枚举落库的是成员名, 读得出来.
    with Session(engine) as session:
        by_kind = {g.kind: g for g in session.exec(select(TaskGroup)).all()}
    assert set(by_kind) == {TaskGroupKind.HISTORY, TaskGroupKind.LOOSE}
    history = by_kind[TaskGroupKind.HISTORY]
    assert history.id in groups
    # 升级时仍排队的任务让历史组保持活跃; 零散任务组是空的常驻组.
    assert history.status is TaskGroupStatus.ACTIVE
    assert by_kind[TaskGroupKind.LOOSE].status is TaskGroupStatus.FINISHED
    engine.dispose()


def test_empty_database_has_only_loose_group(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with Session(engine) as session:
        kinds = [g.kind for g in session.exec(select(TaskGroup)).all()]
    assert kinds == [TaskGroupKind.LOOSE]
    engine.dispose()


def test_downgrade_drops_group_schema(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        _insert_task(conn, "DONE")
    command.upgrade(alembic_cfg, _TARGET)
    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "group_id" not in {row[1] for row in conn.execute(text("PRAGMA table_info(tasks)"))}
        tables = {row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "task_groups" not in tables
        assert conn.execute(text("SELECT COUNT(*) FROM tasks")).scalar_one() == 1
    engine.dispose()


def test_backfill_scales_to_large_task_tables(alembic_cfg: Config) -> None:
    """几万行任务的回填: 全部落到同一组, 且耗时在秒级."""
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    total = 30_000
    with engine.begin() as conn:
        conn.execute(
            text(
                "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < :total) "
                "INSERT INTO tasks (id, type, status, payload, retries, priority, created_at) "
                "SELECT n, 'SCRAPE', 'DONE', '{}', 0, 0, CURRENT_TIMESTAMP FROM seq"
            ),
            {"total": total},
        )
    started = time.perf_counter()
    command.upgrade(alembic_cfg, _TARGET)
    elapsed = time.perf_counter() - started
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM tasks WHERE group_id IS NULL")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(DISTINCT group_id) FROM tasks")).scalar_one() == 1
    assert elapsed < 30
    engine.dispose()


def test_review_tables_get_group_id_and_task_groups_never_reuse_ids(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        for table in ("identity_reviews", "duplicate_reviews", "series_folder_reviews"):
            assert "group_id" in {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            assert f"ix_{table}_group_id" in {row[1] for row in conn.execute(text(f"PRAGMA index_list({table})"))}
        ddl = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'task_groups'")).scalar_one()
        assert "AUTOINCREMENT" in ddl.upper()
    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "group_id" not in {row[1] for row in conn.execute(text("PRAGMA table_info(identity_reviews)"))}
    command.upgrade(alembic_cfg, _TARGET)
    engine.dispose()
