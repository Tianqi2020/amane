"""(12-21 审计 O3) 重算采用做完后自动排一次 NFO 过期检查: 只在有整理记录时、每个分组只排一次."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskGroupKind, TaskType
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, FACET_RERUN_SOURCE
from amane.handlers.models import ScrapePayload
from amane.library.outputs import OutputsStore, set_outputs
from amane.scheduler.auto_model_rerun import SOURCE as MODEL_RERUN_SOURCE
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


async def _finish_all(repo: Repository) -> None:
    while (claimed := await repo.claim_next_task()) is not None:
        assert claimed.id is not None
        await repo.complete_task(claimed.id, {})


@pytest.mark.asyncio
async def test_queues_one_check_after_the_whole_rerun_chain_finishes_when_nfo_records_exist(
    repo: Repository, store: OutputsStore
) -> None:
    """影片重跑做完时演员重跑已接着排上: 等整串做完只查一次, 不是每一步各查一遍全部 NFO."""
    _record_nfo(store)
    auto = OutputsStaleAuto(repo)
    movies = await _rerun_group(repo, finish=True)
    actors = await _rerun_group(repo, finish=False, source="actor_rule_rerun", kind=TaskGroupKind.SYSTEM)
    await auto.on_groups([movies])
    assert await _stale_tasks(repo) == []
    await _finish_all(repo)
    await auto.on_groups([actors])
    (check,) = await _stale_tasks(repo)
    assert "metadata_ids" not in check.payload and check.priority == -1
    await _finish_all(repo)
    await auto.on_groups([movies, actors])
    assert len(await _stale_tasks(repo)) == 1  # 同一分组只排一次


@pytest.mark.asyncio
async def test_the_next_step_is_queued_before_deciding_the_chain_is_over(repo: Repository, store: OutputsStore) -> None:
    """重跑的钩子刚看完「还有一条采用在跑」它就做完了: 这里先让重跑往下走一步, 真没有下一步了才查."""
    _record_nfo(store)
    await _rerun_group(repo, finish=True)
    steps: list[int] = []

    async def underway() -> bool:
        if steps:
            return False
        steps.append(await _rerun_group(repo, finish=False, source=FACET_RERUN_SOURCE, kind=TaskGroupKind.SYSTEM))
        return True

    auto = OutputsStaleAuto(repo, underway)
    await auto.on_groups([])
    assert len(steps) == 1 and await _stale_tasks(repo) == []
    await _finish_all(repo)
    await auto.on_groups([])
    assert len(await _stale_tasks(repo)) == 1


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("rule_rerun", TaskGroupKind.RECOMPUTE),
        (MODEL_RERUN_SOURCE, TaskGroupKind.RECOMPUTE),
        (ACTOR_RERUN_SOURCE, TaskGroupKind.SYSTEM),
        (FACET_RERUN_SOURCE, TaskGroupKind.SYSTEM),
    ],
)
@pytest.mark.asyncio
async def test_every_automatic_rerun_is_followed_by_a_check_even_after_a_restart(
    repo: Repository, store: OutputsStore, source: str, kind: TaskGroupKind
) -> None:
    """(整批审查 建议改 5) 演员、分类、模型补算做完也要查; 通知没到就重启的, 启动时补上 (不看通知里是哪一组)."""
    _record_nfo(store)
    await _rerun_group(repo, finish=True, source=source, kind=kind)
    await OutputsStaleAuto(repo).on_groups([])
    assert len(await _stale_tasks(repo)) == 1


@pytest.mark.asyncio
async def test_a_rerun_that_was_interrupted_before_doing_anything_needs_no_check(
    repo: Repository, store: OutputsStore
) -> None:
    _record_nfo(store)
    await _rerun_group(repo, finish=False)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.fail_task(claimed.id, error="重启")
    await OutputsStaleAuto(repo).on_groups([])
    assert await _stale_tasks(repo) == []


@pytest.mark.asyncio
async def test_a_check_already_running_does_not_swallow_the_new_one(repo: Repository, store: OutputsStore) -> None:
    _record_nfo(store)
    await repo.queue_outputs_stale_check()
    assert await repo.claim_next_task() is not None
    await _rerun_group(repo, finish=False)
    await repo.claim_next_task()
    (scrape,) = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    assert scrape.id is not None
    await repo.complete_task(scrape.id, {})
    await OutputsStaleAuto(repo).on_groups([])
    assert len(await _stale_tasks(repo)) == 2


@pytest.mark.asyncio
async def test_no_check_without_nfo_records_or_for_other_groups(repo: Repository, store: OutputsStore) -> None:
    auto = OutputsStaleAuto(repo)
    await _rerun_group(repo, finish=True, source="recompute")
    await _rerun_group(repo, finish=True, kind=TaskGroupKind.BATCH_SUBMIT)
    _record_nfo(store)
    await auto.on_groups([99999])
    assert await _stale_tasks(repo) == []


@pytest.mark.asyncio
async def test_a_rerun_before_the_first_nfo_is_checked_once_records_exist(
    repo: Repository, store: OutputsStore
) -> None:
    auto = OutputsStaleAuto(repo)
    group = await _rerun_group(repo, finish=True)
    await auto.on_groups([group])
    assert await _stale_tasks(repo) == []  # 落盘前清单里没有 NFO 记录
    _record_nfo(store)
    await auto.on_groups([])  # 之后有了整理记录, 同一分组仍可触发 (前一次没写标记)
    assert len(await _stale_tasks(repo)) == 1
