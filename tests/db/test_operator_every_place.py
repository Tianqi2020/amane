"""每个记操作者的地方: ``ui`` / ``api`` / 带名字各写一次, 旧行不变. 清理记录那处见 ``tests/sources/test_purge.py``."""

import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import Enum, Integer, String, text
from sqlmodel import SQLModel, col, select

from amane.db import operator_stamp, raw_archive
from amane.db.models import Actor, TaskType
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.handlers.models import ScrapePayload
from amane.lineage import runtime
from amane.lineage.store import LineageStore
from amane.operator_context import as_operator

_WRITERS = ("ui", "api", "api:sync-script")
_PARENTS = ("metadata_id", "media_file_id", "actor_id")


@pytest_asyncio.fixture
async def parents(repo: Repository) -> list[dict[str, int]]:
    """每一行各用一组父记录, 免得撞唯一约束."""
    library = await repo.create_library(name="default", path="/")
    assert library.id is not None
    out: list[dict[str, int]] = []
    for i in range(4):
        meta = await repo.upsert_metadata(number=f"OPT-{i:03}", actors=[f"actor-{i}"])
        media = await repo.create_media_file(library.id, path=f"/OPT-{i:03}.mp4")
        async with repo._session() as session:
            actor = (await session.exec(select(Actor).where(col(Actor.name) == f"actor-{i}"))).one()
        assert meta.id is not None
        assert media.id is not None
        assert actor.id is not None
        out.append({"metadata_id": meta.id, "media_file_id": media.id, "actor_id": actor.id})
    return out


def _model(table: str) -> Any:
    return next(m.class_ for m in SQLModel._sa_registry.mappers if getattr(m.class_, "__tablename__", "") == table)


def _build(table: str, index: int, parent: dict[str, int], **extra: str) -> Any:
    """按列类型填齐必填列."""
    values: dict[str, Any] = {}
    for column in SQLModel.metadata.tables[table].columns:
        if column.nullable or column.primary_key or column.default is not None:
            continue
        if column.name in _PARENTS:
            values[column.name] = parent[column.name]
        elif isinstance(column.type, Enum):
            assert column.type.enum_class is not None
            values[column.name] = next(iter(column.type.enum_class))
        elif isinstance(column.type, Integer):
            values[column.name] = index
        elif isinstance(column.type, String) or type(column.type).__name__ == "AutoString":
            values[column.name] = f"v{index}"
        else:
            values[column.name] = []
    return _model(table)(**(values | extra))


async def _add(repo: Repository, row: Any) -> None:
    async with repo._write_session() as session:
        session.add(row)
        await session.commit()


async def _column(repo: Repository, table: str, column: str) -> list[Any]:
    async with repo._session() as session:
        rows = await session.exec(text(f"SELECT {column} FROM {table} ORDER BY id"))  # pyright: ignore[reportCallIssue, reportArgumentType]
        return [row[0] for row in rows.all()]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("table", sorted(set(operator_stamp._DECIDING) - {"tasks"}))
async def test_operator_column(repo: Repository, parents: list[dict[str, int]], table: str) -> None:
    await _add(repo, _build(table, 0, parents[0]))  # 旧行: 没有操作者
    for index, operator in enumerate(_WRITERS, start=1):
        with as_operator(operator):
            await _add(repo, _build(table, index, parents[index]))
    assert await _column(repo, table, "operator") == [None, *_WRITERS]


@pytest.mark.asyncio(loop_scope="function")
async def test_task_operator(repo: Repository) -> None:
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="AAA-000"))
    for index, operator in enumerate(_WRITERS, start=1):
        with as_operator(operator):
            await repo.create_task(TaskType.SCRAPE, ScrapePayload(number=f"AAA-{index:03}"))
    assert await _column(repo, "tasks", "operator") == [None, *_WRITERS]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("table", sorted(operator_stamp._NAMED))
async def test_named_column(repo: Repository, parents: list[dict[str, int]], table: str) -> None:
    column = operator_stamp._NAMED[table]
    unnamed = "manual" if table == "actor_corrections" else "user"
    await _add(repo, _build(table, 0, parents[0]))
    async with repo._write_session() as session:  # 旧行: 直接改库, 不经监听
        await session.exec(text(f"UPDATE {table} SET {column} = 'user'"))  # pyright: ignore[reportCallIssue, reportArgumentType]
        await session.commit()
    for index, operator in enumerate(_WRITERS, start=1):
        with as_operator(operator):
            await _add(repo, _build(table, index, parents[index], **{column: unnamed}))
    assert await _column(repo, table, column) == ["user", *_WRITERS]


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(store)
    yield store
    runtime.set_store(None)
    await store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_second_layer_field_record(repo: Repository, lineage: LineageStore) -> None:
    meta = await repo.upsert_metadata(number="OPT-100", title="t0")
    assert meta.id is not None
    legacy = {"field": "title", "item_index": 0, "value": '"t0"', "value_hash": "legacy", "origin": "manual"}
    await lineage.record_changes("OPT-100", "", [legacy], fields=["title"], source="manual", decided_by="user")
    for index, operator in enumerate(_WRITERS, start=1):
        with as_operator(operator):
            await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title=f"t{index}")
    rows = await lineage.rows("field_values", {"number": "OPT-100", "field": "title"}, current=False)
    start = next(i for i, row in enumerate(rows) if row["value_hash"] == "legacy")
    assert [row["decided_by"] for row in rows[start:]] == ["user", *_WRITERS]


@pytest.mark.asyncio(loop_scope="function")
async def test_field_change_archive(repo: Repository, tmp_path: Path) -> None:
    meta = await repo.upsert_metadata(number="OPT-200", title="t0")
    assert meta.id is not None
    previous = raw_archive.get_archive_dir()
    raw_archive.set_archive_dir(tmp_path)
    try:
        old = {"changed_at": "2000-01-01T00:00:00+00:00", "kind": "metadata", "subject_id": meta.id}
        old |= {"field": "title", "before": "a", "after": "b", "source": "manual"}
        line = json.dumps(old, separators=(",", ":"))
        (tmp_path / "field-changes-200001.jsonl").write_text(line + "\n", encoding="utf-8")
        for index, operator in enumerate(_WRITERS, start=1):
            with as_operator(operator):
                await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title=f"t{index}")
        rows = raw_archive.read_field_changes("metadata", meta.id, 10)
    finally:
        raw_archive.set_archive_dir(previous)
    assert [row.get("operator") for row in reversed(rows)] == [None, *_WRITERS]
    assert rows[-1] == old
