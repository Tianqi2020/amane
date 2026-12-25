"""任务列表按创建时间倒序的索引: 迁移建得出、退得掉, 列表的默认查询确实用它."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection

from amane.db.models import TaskType
from amane.db.repository import Repository
from tests.helpers import alembic_config

_INDEX = "ix_tasks_created_at"


def _create_sql(conn: Connection) -> str | None:
    return conn.execute(text("SELECT sql FROM sqlite_master WHERE name = :name"), {"name": _INDEX}).scalar()


def test_index_up_and_down(tmp_path: Path) -> None:
    config: Config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    for step, target, present in ((command.upgrade, "277e6c1b5c9d", True), (command.downgrade, "b7f41c9a2e60", False)):
        step(config, target)
        with engine.connect() as conn:
            sql = _create_sql(conn)
        assert (sql is not None and "(created_at DESC)" in sql) is present
    engine.dispose()


@pytest.mark.asyncio(loop_scope="function")
async def test_default_list_reads_by_index_without_sorting(repo: Repository) -> None:
    for i in range(3):
        await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": f"AAA-{i}"})
    seen: list[tuple[str, Any]] = []

    def record(conn: object, cursor: object, statement: str, parameters: Any, *_: object) -> None:
        if statement.startswith("SELECT tasks."):
            seen.append((statement, parameters))

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    listed = await repo.list_tasks(roots_only=True)
    event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    assert [t.id for t in listed] == sorted((t.id for t in listed if t.id is not None), reverse=True)
    statement, parameters = seen[0]
    async with repo._engine.connect() as conn:
        rows = await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
        plan = [row._mapping["detail"] for row in rows]
    assert plan == [f"SCAN tasks USING INDEX {_INDEX}"]
