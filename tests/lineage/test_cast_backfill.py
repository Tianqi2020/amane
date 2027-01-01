"""(fork, Q336) 演员表改动补记主流程: 可信度分层、找不到记 ``evidence_lost``、重跑新增 0 行、主库不写. 读取器与解释器用假的."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.cast_explain import CastSignals
from amane.db.repository import Repository
from amane.enums import TaskType
from amane.handlers import LineageBackfillPayload
from amane.lineage import cast_backfill as backfill
from amane.lineage import cast_changes as cc
from amane.lineage.cast_backfill_worker import Hooks
from amane.lineage.store import LineageStore


@pytest_asyncio.fixture
async def lineage(tmp_path: Path):
    store = LineageStore(tmp_path / "lineage.db")
    yield store
    await store.close()


def _snapshot(snapshot_id: int, site: str, names: Sequence[str] = (), films: Sequence[str] = ()) -> Any:
    return SimpleNamespace(
        site_key=site,
        snapshot_id=snapshot_id,
        detail_url=f"https://example.invalid/{site}",
        fetched_at=datetime(2026, 12, 20, tzinfo=UTC),
        payload={"actors": [{"name": n} for n in names], "film_numbers": list(films)},
        ref=f"snapshot:{site}@2026-12-20T00:00",
    )


class FakeReader:
    def __init__(self) -> None:
        self.backups: list[Any] = [SimpleNamespace(name="amane.db.one.bak")]
        self.skipped: list[Any] = []
        self.tasks: dict[int, Any] = {}
        self.movies: dict[str, list[Any]] = {}
        self.timelines: dict[tuple[int, str], Any] = {}
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def task_result(self, task_id: int, at: datetime | None = None) -> Any:
        return self.tasks.get(task_id)

    def movie_snapshots(self, number: str, at: datetime, *, metadata_id: int | None = None, site_key=None) -> list[Any]:
        return self.movies.get(number, [])

    def actor_snapshots(self, actor_id: int, at: datetime, *, site_key=None) -> list[Any]:
        return []

    def costar_keys(self) -> list[tuple[int, str]]:
        return sorted(self.timelines)

    def costar_timeline(self, metadata_id: int, name: str) -> Any:
        return self.timelines.get((metadata_id, name), SimpleNamespace(points=(), changes=()))

    def actor_corrections(self, *, actor_id=None, kinds=None) -> list[Any]:
        return []

    def actor_renames(self) -> list[Any]:
        return []

    def recompute_results(self, *, metadata_id=None, number=None, run_id=None) -> list[Any]:
        return []


def _annotate(changes: Sequence[cc.CastChange], signals: CastSignals) -> list[cc.CastChange]:
    out = []
    for change in changes:
        found = signals.evidence[change.person]
        if change.change is cc.ChangeKind.REMOVED:
            reason = cc.Reason.NO_SOURCE_LISTS
        else:
            reason = cc.Reason.MULTI_SOURCE if len(found.listings) > 1 else cc.Reason.SINGLE_SOURCE
        out.append(replace(change, reason=reason, listings=found.listings, pages=found.pages))
    return out


def _hooks() -> Hooks:
    return Hooks(
        annotate=_annotate,
        resolve_trigger=lambda task_id, **_: cc.CastTrigger(kind=cc.TriggerKind.SCRAPE, task_id=task_id),
        origin_trigger=lambda origin, **kw: cc.CastTrigger(kind=cc.TriggerKind.MANUAL, refs={"origin": origin}),
        coverage_gaps=None,
    )


async def _scrape(store: LineageStore, mid: int, number: str, task_id: int, names: Sequence[str], source="scrape"):
    values = [
        {
            "field": "actors",
            "item_index": i,
            "value": json.dumps(n, ensure_ascii=False),
            "value_hash": n,
            "origin": "site",
        }
        for i, n in enumerate(names)
    ]
    values.append({"field": "title", "value": '"t"', "value_hash": "t", "origin": "site"})
    await store.record_judgment(
        {"metadata_id": mid, "number": number, "variant": "", "task_id": task_id},
        [],
        [{**v, "task_id": task_id} for v in values],
        source=source,
    )


async def _rows(store: LineageStore, mid: int) -> list[cc.CastChange]:
    return [r.change for r in await cc.list_for_movie(await store.connection(), mid)]


def _main_digest(tmp_path: Path) -> str:
    with closing(sqlite3.connect(tmp_path / "amane.db")) as conn:
        return hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()


@pytest.mark.asyncio
async def test_batches_are_graded_and_rerun_adds_nothing(
    lineage: LineageStore, repo: Repository, tmp_path: Path
) -> None:
    meta = await repo.upsert_metadata("AAA-001", actors=["甲子", "乙子"])
    assert meta.id is not None
    mid = meta.id
    await _scrape(lineage, mid, "AAA-001", 1, ["甲子"])
    await _scrape(lineage, mid, "AAA-001", 2, ["甲子", "乙子", "丙子"])  # 乙子有任务记录, 丙子什么都没有
    await _scrape(lineage, mid, "AAA-001", 3, ["甲子"], source="write_fields")

    reader = FakeReader()
    reader.movies["AAA-001"] = [_snapshot(1, "javbus", ["乙子"])]
    reader.tasks[2] = SimpleNamespace(
        task_id=2,
        type="scrape",
        payload={},
        result={"costars": [{"name": "乙子", "status": "adopted", "reason": "profile_backed"}]},
        root_task_id=None,
        group_id=None,
        operator=None,
        created_at=None,
        found_in="amane.db.one.bak",
        root=None,
        run_id=None,
    )
    before = _main_digest(tmp_path)
    runner = backfill.CastBackfill(tmp_path, reader_factory=lambda _: reader, hooks=_hooks())
    summary = await runner.run(tmp_path / "lineage.db")

    rows = {(c.person, c.change, c.source): c for c in await _rows(lineage, mid)}
    added_b = rows[("乙子", cc.ChangeKind.ADDED, "scrape")]
    assert added_b.certainty is cc.Certainty.RECORDED
    assert "task_result:2@amane.db.one.bak" in added_b.evidence_from
    lost = rows[("丙子", cc.ChangeKind.ADDED, "scrape")]
    assert lost.certainty is cc.Certainty.UNKNOWN and lost.reason is cc.Reason.EVIDENCE_LOST
    assert lost.searched and "依据未留存" in lost.reason_text
    manual = rows[("乙子", cc.ChangeKind.REMOVED, "write_fields")]
    assert manual.reason is cc.Reason.MANUAL and manual.certainty is cc.Certainty.RECORDED and manual.note
    # 第一批之前名单是什么不知道 (没有更早的判定), 不记
    assert ("甲子", cc.ChangeKind.ADDED, "scrape") not in rows
    assert summary.done and summary.rows_written == 4 and summary.films_scanned == 1
    assert summary.backups_read == ["amane.db.one.bak"] and reader.closed
    assert _main_digest(tmp_path) == before
    assert await backfill.backfill_done(tmp_path / "lineage.db")

    again = await runner.run(tmp_path / "lineage.db")
    assert again.rows_written == 0 and len(await _rows(lineage, mid)) == 4


@pytest.mark.asyncio
async def test_removal_with_snapshots_is_reconstructed_and_emptied_list_is_seen(
    lineage: LineageStore, repo: Repository, tmp_path: Path
) -> None:
    meta = await repo.upsert_metadata("BBB-002", actors=[])
    assert meta.id is not None
    await _scrape(lineage, meta.id, "BBB-002", 1, ["甲子"])
    await _scrape(lineage, meta.id, "BBB-002", 2, [])
    reader = FakeReader()
    reader.movies["BBB-002"] = [_snapshot(1, "javbus", [])]
    await backfill.CastBackfill(tmp_path, reader_factory=lambda _: reader, hooks=_hooks()).run(tmp_path / "lineage.db")
    (row,) = await _rows(lineage, meta.id)
    assert row.change is cc.ChangeKind.REMOVED and row.anchor.startswith("fv-empty:")
    assert row.certainty is cc.Certainty.RECONSTRUCTED and row.after_list == ()


@pytest.mark.asyncio
async def test_costar_history_and_old_record_summary(lineage: LineageStore, repo: Repository, tmp_path: Path) -> None:
    meta = await repo.upsert_metadata("CCC-003", actors=["甲子"])
    assert meta.id is not None
    await lineage.connection()

    def state(status: str, reason: str | None) -> Any:
        return SimpleNamespace(
            record_id=7,
            status=status,
            reason=reason,
            sources=("javbus",),
            written={},
            basis=None,
            updated_at=datetime(2026, 12, 21, tzinfo=UTC),
        )

    old = SimpleNamespace(
        found_in="amane.db.one.bak", at=datetime(2026, 12, 15, tzinfo=UTC), state=state("PENDING", "single_source")
    )
    now = SimpleNamespace(found_in="amane.db", at=None, state=state("ADOPTED", "approved"))
    reader = FakeReader()
    reader.timelines[(meta.id, "乙子")] = SimpleNamespace(
        points=(old, now), changes=(SimpleNamespace(earlier=old, later=now),)
    )
    reader.timelines[(meta.id, "丙子")] = SimpleNamespace(
        points=(SimpleNamespace(found_in="amane.db", at=None, state=state("PENDING", "single_source")),), changes=()
    )
    reader.movies["CCC-003"] = [_snapshot(1, "javbus", ["丙子"])]
    runner = backfill.CastBackfill(tmp_path, reader_factory=lambda _: reader, hooks=_hooks())
    await runner.run(tmp_path / "lineage.db")
    rows = {c.person: c for c in await _rows(lineage, meta.id)}
    changed = rows["乙子"]
    assert changed.costar is not None
    assert (changed.costar.status_before, changed.costar.status_after) == ("pending", "adopted")
    assert changed.reason is cc.Reason.COSTAR_DECIDED and changed.occurred_after == "2026-12-15T00:00:00+00:00"
    assert changed.reason_text.startswith("共演待审里定的：pending → adopted（在 ")  # 状态后面直接接时间段
    assert "approved" not in changed.reason_text
    summary = rows["丙子"]
    assert summary.costar is not None and "javbus" in (summary.costar.basis or "")
    assert (await runner.run(tmp_path / "lineage.db")).rows_written == 0


@pytest.mark.asyncio
async def test_startup_queues_once_only_when_needed(lineage: LineageStore, repo: Repository, tmp_path: Path) -> None:
    path = tmp_path / "lineage.db"
    await lineage.connection()
    await backfill.queue_cast_backfill(repo, path)  # 还没有演员行
    assert not await repo.list_tasks(task_types=[TaskType.LINEAGE_BACKFILL])
    await _scrape(lineage, 1, "DDD-004", 1, ["甲子"])
    await backfill.queue_cast_backfill(repo, path)
    await backfill.queue_cast_backfill(repo, path)
    tasks = await repo.list_tasks(task_types=[TaskType.LINEAGE_BACKFILL])
    assert len(tasks) == 1
    assert LineageBackfillPayload.model_validate(tasks[0].payload).steps == ["cast"]
    await backfill.CastBackfill(tmp_path, reader_factory=lambda _: FakeReader(), hooks=_hooks()).run(path)
    assert not await backfill.backfill_needed(path)


@pytest.mark.asyncio
async def test_with_the_real_reader_the_task_result_comes_from_a_backup(
    lineage: LineageStore, repo: Repository, tmp_path: Path
) -> None:
    meta = await repo.upsert_metadata("EEE-005", actors=["甲子", "乙子"])
    assert meta.id is not None
    task = await repo.create_task(TaskType.SCRAPE, {})
    assert task.id is not None
    with closing(sqlite3.connect(tmp_path / "amane.db")) as conn:
        result = {"costars": [{"name": "乙子", "status": "adopted", "reason": "profile_backed"}]}
        conn.execute("UPDATE tasks SET result = ? WHERE id = ?", (json.dumps(result, ensure_ascii=False), task.id))
        conn.commit()
        backup = tmp_path / "amane.db.pre-clean-21000101T0000Z.bak"
        with closing(sqlite3.connect(backup)) as copy:
            conn.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        conn.execute("DELETE FROM tasks")
        conn.commit()
    await _scrape(lineage, meta.id, "EEE-005", 0, ["甲子"])
    await _scrape(lineage, meta.id, "EEE-005", task.id, ["甲子", "乙子"])

    summary = await backfill.CastBackfill(tmp_path, hooks=_hooks()).run(tmp_path / "lineage.db")

    (row,) = await _rows(lineage, meta.id)
    assert row.person == "乙子" and row.certainty is cc.Certainty.RECORDED
    assert f"task_result:{task.id}@{backup.name}" in row.evidence_from
    assert summary.backups_read == [backup.name]


@pytest.mark.asyncio
async def test_reader_is_closed_before_run_returns(lineage: LineageStore, tmp_path: Path, repo: Repository) -> None:
    """关读取端慢时, ``run`` 返回那一刻也已经关完."""

    class SlowToClose(FakeReader):
        def close(self) -> None:
            time.sleep(0.2)
            super().close()

    meta = await repo.upsert_metadata("BBB-003", actors=[])
    assert meta.id is not None
    await _scrape(lineage, meta.id, "BBB-003", 1, ["甲子"])  # 建出第二层的表
    reader = SlowToClose()
    await backfill.CastBackfill(tmp_path, reader_factory=lambda _: reader, hooks=_hooks()).run(tmp_path / "lineage.db")
    assert reader.closed
