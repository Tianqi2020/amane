"""按番号查已完成刮削任务的部分索引: 迁移建得出、退得掉, 查询确实用它; ``numbers_present`` 走番号索引. (fork)"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text

from amane.db.repository import Repository
from tests.helpers import alembic_config

_INDEX = "ix_tasks_scrape_done_number"


def test_index_up_and_down(tmp_path: Path) -> None:
    config: Config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    for step, target, present in ((command.upgrade, "b7e2f4a19c83", True), (command.downgrade, "a5e0c7b93d14", False)):
        step(config, target)
        with engine.connect() as conn:
            sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = :name"), {"name": _INDEX}).scalar()
        assert (sql is not None) is present
    engine.dispose()


async def _plans(repo: Repository, table: str, action: Any) -> list[str]:
    """``action`` 里读 ``table`` 的语句的查询计划."""
    seen: list[tuple[str, Any]] = []

    def record(conn: object, cursor: object, statement: str, parameters: Any, *_: object) -> None:
        if f"FROM {table}" in statement:
            seen.append((statement, parameters))

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    try:
        await action()
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    async with repo._engine.connect() as conn:
        return [
            row._mapping["detail"]
            for statement, parameters in seen
            for row in await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
        ]


@pytest.mark.asyncio(loop_scope="function")
async def test_site_ok_numbers_reads_by_number_index(repo: Repository) -> None:
    since = datetime(2026, 1, 1, tzinfo=UTC)
    plan = await _plans(repo, "tasks", lambda: repo.list_site_ok_numbers("dmm", ["AAA-001", "BBB-002"], since))
    assert any(_INDEX in line for line in plan), plan


@pytest.mark.asyncio(loop_scope="function")
async def test_numbers_present_searches_number_index(repo: Repository) -> None:
    plan = await _plans(repo, "metadata", lambda: repo.numbers_present(["aaa-001", "BBB-002"]))
    assert any(line.startswith("SEARCH metadata") and "ix_metadata_number" in line for line in plan), plan
