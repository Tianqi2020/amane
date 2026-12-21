"""(12-21 审计 O3) 重算采用做完后自动排一次 NFO 过期检查: 只在有整理记录时、每个分组只排一次."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskGroupKind, TaskType
from amane.handlers.models import ScrapePayload
from amane.library.outputs import OutputsStore, set_outputs
from amane.scheduler.outputs_stale_auto import OutputsStaleAuto

if TYPE_CHECKING:
    from amane.db.repository import Repository


_V1_SCHEMA = """
CREATE TABLE outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, path TEXT NOT NULL, path_key TEXT NOT NULL, library_id INTEGER,
    library_root TEXT, root_key TEXT, kind TEXT NOT NULL, action TEXT NOT NULL, from_path TEXT, to_path TEXT, metadata_id INTEGER,
    media_file_id INTEGER, number TEXT, task_id INTEGER, code_version TEXT NOT NULL, test_mode INTEGER NOT NULL DEFAULT 0,
    journal_seq INTEGER, entry TEXT, size INTEGER, mtime_ns INTEGER, sha256 TEXT, link_target TEXT, content BLOB, note TEXT,
    superseded_by INTEGER, superseded_at TEXT
);
CREATE UNIQUE INDEX ux_outputs_current ON outputs(path_key) WHERE superseded_by IS NULL;
CREATE TABLE output_checks (output_id INTEGER PRIMARY KEY, checked_at TEXT NOT NULL, task_id INTEGER, status TEXT NOT NULL, detail TEXT);
"""


def _make_store(path: Path, *, with_nfo: bool) -> OutputsStore:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(_V1_SCHEMA)
    if with_nfo:
        conn.execute(
            "INSERT INTO outputs (at, path, path_key, kind, action, code_version) "
            "VALUES ('t', '/lib/AAA-001/AAA-001.nfo', '/lib/aaa-001/aaa-001.nfo', 'nfo', 'create', 'v')"
        )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    return OutputsStore(path)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = _make_store(tmp_path / "_data" / "outputs.db", with_nfo=False)
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


def _record_nfo(store: OutputsStore) -> None:
    assert store.path is not None
    conn = sqlite3.connect(store.path)
    conn.execute(
        "INSERT INTO outputs (at, path, path_key, kind, action, code_version) "
        "VALUES ('t', '/lib/AAA-001/AAA-001.nfo', '/lib/aaa-001/aaa-001.nfo', 'nfo', 'create', 'v')"
    )
    conn.commit()
    conn.close()


async def _rerun_group(
    repo: Repository, *, finish: bool, source: str = "rule_rerun", kind=TaskGroupKind.RECOMPUTE
) -> int:
    group = await repo.create_task_group(kind, "", {"source": source})
    assert group.id is not None
    tasks = await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="AAA-001", offline=True)], group_id=group.id)
    if finish:
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        await repo.complete_task(claimed.id, {})
    assert tasks
    return group.id


async def _stale_tasks(repo: Repository) -> list:
    return await repo.find_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK])


@pytest.mark.asyncio
async def test_queues_one_check_after_the_rule_rerun_group_finishes_when_nfo_records_exist(
    repo: Repository, store: OutputsStore
) -> None:
    _record_nfo(store)
    auto = OutputsStaleAuto(repo)
    group = await _rerun_group(repo, finish=True)
    unfinished = await _rerun_group(repo, finish=False)
    await auto.on_groups([unfinished])
    assert await _stale_tasks(repo) == []  # 重算与采用还没做完
    await auto.on_groups([group])
    assert len(await _stale_tasks(repo)) == 1
    for task in await _stale_tasks(repo):
        assert task.id is not None
        await repo.delete_task(task.id)
    await auto.on_groups([group])
    assert await _stale_tasks(repo) == []  # 同一分组只排一次


@pytest.mark.asyncio
async def test_no_check_without_nfo_records_or_for_other_groups(repo: Repository, store: OutputsStore) -> None:
    auto = OutputsStaleAuto(repo)
    group = await _rerun_group(repo, finish=True)
    await auto.on_groups([group])
    assert await _stale_tasks(repo) == []  # 落盘前清单里没有 NFO 记录
    _record_nfo(store)
    other = await _rerun_group(repo, finish=True, source="recompute")
    manual = await _rerun_group(repo, finish=True, kind=TaskGroupKind.BATCH_SUBMIT)
    await auto.on_groups([other, manual, 99999])
    assert await _stale_tasks(repo) == []
    await auto.on_groups([group])  # 之后有了整理记录, 同一分组仍可触发 (前一次没写标记)
    assert len(await _stale_tasks(repo)) == 1
