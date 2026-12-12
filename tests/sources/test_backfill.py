"""来源库回填: 抓取时间怎么补 (任务记录 / 旧 NFO 导入 / 无任务记录)、归档导入、幂等、取代链、任务外壳."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.db import raw_archive
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers import SourcesBackfillHandler, SourcesBackfillPayload
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.backfill import (
    BackfillItem,
    ScrapeRecord,
    infer_fetch_time,
    item_from_archive_row,
    scrape_record_from_task,
    write_snapshots,
)
from amane.sources.store import TIME_BASIS_ARCHIVE, TIME_BASIS_IMPORT_INFERRED, TIME_BASIS_TASK, decode_payload

T1 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
UPDATED = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
NAIVE_JAN1 = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)  # 库里读出的时间不带时区
NAIVE_JAN2 = datetime(2026, 1, 2, tzinfo=UTC).replace(tzinfo=None)


def _snap(title: str, url: str = "https://x.test/d/1", **extra: Any) -> dict[str, Any]:
    return {"number": "AAA-001", "title": title, "source_url": url, **extra}


def _records() -> list[ScrapeRecord]:
    return [
        ScrapeRecord(10, T1, frozenset({"dmm", "javbus"}), False),
        ScrapeRecord(20, T2, frozenset({"javbus", "r18dev:jp"}), False),
        ScrapeRecord(5, T1, frozenset(), True),
    ]


def test_scrape_record_extraction_uses_ok_outcomes_rescue_sources_and_legacy_flag() -> None:
    result = {
        "metadata_id": 7,
        "outcomes": [
            {"site": "dmm", "outcome": "ok"},
            {"site": "javbus", "outcome": "cache_hit"},
            {"site": "javdb", "outcome": "failed"},
        ],
        "rescue_sources": ["wayback_dmm"],
    }
    got = scrape_record_from_task(3, NAIVE_JAN1, NAIVE_JAN2, {"legacy_nfo": True}, result)
    assert got is not None
    metadata_id, record = got
    assert metadata_id == 7 and record.task_id == 3 and record.legacy_nfo
    assert record.fetched_sites == {"dmm", "wayback_dmm"}
    assert record.at == datetime(2026, 1, 2, tzinfo=UTC)  # 取 started_at, 补成 UTC
    assert scrape_record_from_task(4, NAIVE_JAN1, None, {}, {"metadata_id": None}) is None
    created_only = scrape_record_from_task(4, NAIVE_JAN1, None, {}, {"metadata_id": 1})
    assert created_only is not None and created_only[1].at == datetime(2026, 1, 1, tzinfo=UTC)


def test_fetch_time_uses_latest_task_that_really_fetched_the_site() -> None:
    when = infer_fetch_time(_records(), "javbus", _snap("x"), UPDATED)
    assert (when.fetched_at, when.time_basis, when.task_id, when.note) == (T2, TIME_BASIS_TASK, 20, None)
    when = infer_fetch_time(_records(), "dmm", _snap("x"), UPDATED)
    assert (when.fetched_at, when.task_id) == (T1, 10)  # 之后的任务没再抓过 dmm


def test_fetch_time_for_legacy_nfo_uses_import_task() -> None:
    when = infer_fetch_time(_records(), "local_nfo", _snap("x"), UPDATED)
    assert (when.fetched_at, when.time_basis, when.task_id) == (T1, TIME_BASIS_IMPORT_INFERRED, 5)
    assert "导入任务 #5" in (when.note or "")


@pytest.mark.parametrize(
    ("site", "snapshot", "records"),
    [
        ("mgstage", _snap("x"), _records()),  # 没有任何任务抓过这个站
        ("dmm", _snap("x", _restored_from={"backup": "b"}), _records()),  # 从备份还原的快照
        ("dmm", _snap("x"), []),  # 任务记录已被清除
        ("local_nfo", _snap("x"), [ScrapeRecord(1, T1, frozenset({"dmm"}), False)]),  # 没有旧 NFO 导入任务
    ],
)
def test_fetch_time_falls_back_to_updated_at(site: str, snapshot: dict, records: list[ScrapeRecord]) -> None:
    when = infer_fetch_time(records, site, snapshot, UPDATED.replace(tzinfo=None))  # 库里的时间不带时区
    assert (when.fetched_at, when.time_basis, when.task_id) == (UPDATED, TIME_BASIS_IMPORT_INFERRED, None)
    assert (when.note or "").startswith("无任务记录")


def test_archive_row_conversion_recomputes_hash_inputs_and_skips_incomplete_rows() -> None:
    row = {
        "archived_at": "2026-11-01T00:00:00+00:00",
        "kind": "metadata",
        "subject_id": 4,
        "subject": "AAA-001",
        "site": "dmm",
        "reason": "overwritten",
        "task_id": 9,
        "payload": _snap("旧"),
        "payload_sha256": "old-style-hash",
    }
    item = item_from_archive_row(row)
    assert item is not None
    assert (item.subject_kind, item.metadata_id, item.actor_id, item.time_basis) == (
        "movie",
        4,
        None,
        TIME_BASIS_ARCHIVE,
    )
    assert item.fetched_at == datetime(2026, 11, 1, tzinfo=UTC) and item.detail_url == "https://x.test/d/1"
    assert "overwritten" in (item.note or "")
    actor = item_from_archive_row({**row, "kind": "actor", "subject": "某演员"})
    assert actor is not None and (actor.subject_kind, actor.actor_id, actor.metadata_id) == ("actor", 4, None)
    assert item_from_archive_row({**row, "subject": None}) is None
    assert item_from_archive_row({**row, "archived_at": "bad"}) is None
    assert item_from_archive_row({**row, "kind": "other"}) is None


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    s = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    yield s
    await s.close()
    await pages.close()


def _item(title: str, when: datetime, basis: str, **kw: Any) -> BackfillItem:
    return BackfillItem(
        subject_kind="movie",
        subject_key="AAA-001",
        site_key="dmm",
        payload=_snap(title),
        fetched_at=when,
        time_basis=basis,
        detail_url="https://x.test/d/1",
        **kw,
    )


async def _rows(store: SourcesStore) -> list[dict]:
    return await ao.history_rows(await store.connection(), "snapshots")


@pytest.mark.asyncio
async def test_write_builds_supersession_chain_and_is_idempotent(store: SourcesStore) -> None:
    items = [
        _item("现在", T2, TIME_BASIS_TASK, task_id=20),
        _item("旧二", datetime(2026, 12, 5, tzinfo=UTC), TIME_BASIS_ARCHIVE),
        _item("旧一", datetime(2026, 12, 1, tzinfo=UTC), TIME_BASIS_ARCHIVE),
    ]
    counts = await write_snapshots(store, items)
    assert counts.written == {TIME_BASIS_TASK: 1, TIME_BASIS_ARCHIVE: 2} and counts.duplicates == 0
    rows = await _rows(store)
    by_title = {decode_payload(r["payload"])["title"]: r for r in rows}
    assert by_title["现在"]["superseded_by"] is None and by_title["现在"]["task_id"] == 20
    assert by_title["旧二"]["superseded_by"] == by_title["现在"]["id"]
    assert by_title["旧一"]["superseded_by"] == by_title["旧二"]["id"]
    assert by_title["旧一"]["superseded_at"] == "2026-12-01T00:00:00+00:00"  # 归档行: 被取代时间 = 归档时间
    assert all(r["source"] == "backfill" and r["time_basis"] for r in rows)
    again = await write_snapshots(store, items)
    assert again.total_written == 0 and again.duplicates == 3
    assert len(await _rows(store)) == 3


@pytest.mark.asyncio
async def test_archive_only_chain_ends_with_superseded_by_zero_and_hash_uses_current_rule(store: SourcesStore) -> None:
    gone = _item("整站没了", datetime(2026, 12, 1, tzinfo=UTC), TIME_BASIS_ARCHIVE)
    await write_snapshots(store, [gone])
    (row,) = await _rows(store)
    assert row["superseded_by"] == 0 and row["superseded_at"] == "2026-12-01T00:00:00+00:00"
    assert row["payload_sha256"] == raw_archive.payload_sha256({**gone.payload, "_stale": {"at": "x"}})  # 标记键不影响
    conn = await store.connection()
    assert await ao.current_rows(conn, "snapshots") == []


@pytest.mark.asyncio
async def test_backfill_never_displaces_or_duplicates_live_rows(store: SourcesStore) -> None:
    from amane.aggregate.models import SiteObservation

    live = SiteObservation(
        key="dmm", payload=_snap("实时"), detail_url="https://x.test/d/1", fetched_at=T2, pages=[], duration_ms=1
    )
    await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[live])
    counts = await write_snapshots(
        store,
        [
            _item("实时", T1, TIME_BASIS_TASK, task_id=1),  # 与实时当前行内容相同: 不写
            _item("更早", datetime(2026, 12, 1, tzinfo=UTC), TIME_BASIS_ARCHIVE),
        ],
    )
    assert counts.duplicates == 1 and counts.written == {TIME_BASIS_ARCHIVE: 1}
    rows = await _rows(store)
    live_row = next(r for r in rows if r["time_basis"] == "observed")
    old = next(r for r in rows if r["time_basis"] == TIME_BASIS_ARCHIVE)
    assert live_row["superseded_by"] is None and old["superseded_by"] == live_row["id"]


@pytest.mark.asyncio
async def test_empty_snapshots_are_not_written_and_sibling_urls_stay_separate(store: SourcesStore) -> None:
    sibling = BackfillItem(
        "movie",
        "AAA-001",
        "dmm",
        _snap("乙", "https://x.test/d/2"),
        T1,
        TIME_BASIS_TASK,
        detail_url="https://x.test/d/2",
    )
    empty = BackfillItem("movie", "AAA-001", "javbus", {"number": "AAA-001"}, T1, TIME_BASIS_TASK)
    counts = await write_snapshots(store, [_item("甲", T1, TIME_BASIS_TASK), sibling, empty])
    assert counts.empty == 1 and counts.total_written == 2
    assert [r["superseded_by"] for r in await _rows(store)] == [None, None]  # 兄弟条目互不取代


# ---------------------------------------------------------------- 任务外壳


async def _scrape(repo: Repository, metadata_id: int, ok: list[str], *, legacy: bool = False) -> int:
    task = await repo.create_task(TaskType.SCRAPE, {"number": "AAA-001", "legacy_nfo": legacy})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id
    assert task.id is not None
    await repo.complete_task(
        task.id,
        {
            "type": "scrape",
            "metadata_id": metadata_id,
            "field_sources": {},
            "failed_sites": [],
            "outcomes": [{"site": s, "outcome": "ok"} for s in ok] + [{"site": "javdb", "outcome": "cache_hit"}],
        },
    )
    return task.id


@pytest.mark.asyncio(loop_scope="function")
async def test_task_backfills_main_raw_and_archive_idempotently(repo: Repository, tmp_path: Path) -> None:
    raw = {
        "dmm": _snap("D", "https://dmm.test/1"),
        "javdb": _snap("J", "https://javdb.test/1"),
        "local_nfo": {"number": "AAA-001", "title": "N", "source_url": ""},
        "wayback": {"number": "AAA-001"},  # 空快照
    }
    meta = await repo.upsert_metadata("AAA-001", title="T", raw=raw)
    assert meta.id is not None
    scrape_id = await _scrape(repo, meta.id, ["dmm"])
    import_id = await _scrape(repo, meta.id, [], legacy=True)
    data = tmp_path / "data"
    archive = data / "archive"
    archive.mkdir(parents=True)
    old = {
        "archived_at": "2026-12-02T00:00:00+00:00",
        "kind": "metadata",
        "subject_id": meta.id,
        "subject": "AAA-001",
        "site": "dmm",
        "reason": "overwritten",
        "task_id": 3,
        "payload": _snap("D 旧", "https://dmm.test/1"),
        "payload_sha256": "stale-hash",
    }
    (archive / "raw-snapshots-202612.jsonl").write_text(
        json.dumps(old, ensure_ascii=False) + "\n" + "not json\n" + json.dumps({**old, "subject": None}) + "\n",
        encoding="utf-8",
    )

    pages = RawPageStore(data / RAW_PAGES_DB_NAME)
    store = SourcesStore(data / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    try:
        handler = SourcesBackfillHandler(repo, data_dir=data)
        first = await handler.handle(SourcesBackfillPayload())
        assert first.success and first.result is not None
        r = first.result
        assert (r.metadata_scanned, r.snapshots_seen, r.snapshots_empty, r.scrape_tasks) == (1, 4, 1, 2)
        assert r.written == 4 and r.written_by_basis == {"archive": 1, "import_inferred": 2, "task": 1}
        assert (r.archive_files, r.archive_rows, r.archive_skipped) == (1, 2, 1)
        assert r.totals_by_basis == r.written_by_basis and r.backup is None

        rows = await _rows(store)
        by_site = {(x["site_key"], x["time_basis"]): x for x in rows}
        assert by_site[("dmm", "task")]["task_id"] == scrape_id and by_site[("dmm", "task")]["superseded_by"] is None
        assert by_site[("local_nfo", "import_inferred")]["task_id"] == import_id
        no_task = by_site[("javdb", "import_inferred")]
        assert (
            no_task["task_id"] is None
            and no_task["note"] == "无任务记录"
            and no_task["detail_url"] == "https://javdb.test/1"
        )
        old_row = by_site[("dmm", "archive")]
        assert old_row["superseded_by"] == by_site[("dmm", "task")]["id"] and "overwritten" in old_row["note"]
        assert old_row["payload_sha256"] == raw_archive.payload_sha256(
            old["payload"]
        )  # 新口径重算, 不用 jsonl 里的旧哈希
        assert all(x["metadata_id"] == meta.id for x in rows)

        second = await handler.handle(SourcesBackfillPayload())
        assert second.result is not None and second.result.written == 0 and second.result.duplicates == 4
        assert len(await _rows(store)) == 4
        # 主库只读: 回填没改影片
        again = await repo.get_metadata(meta.id)
        assert again is not None and again.raw == raw
    finally:
        sources_runtime.set_store(None)
        await store.close()
        await pages.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_task_backs_up_existing_sources_db_first(repo: Repository, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    store = SourcesStore(data / SOURCES_DB_NAME)
    await store.connection()
    sources_runtime.set_store(store)
    try:
        result = await SourcesBackfillHandler(repo, data_dir=data).handle(SourcesBackfillPayload())
        assert result.result is not None and result.result.backup is not None
        backup = Path(result.result.backup)
        assert backup.is_file() and backup.parent.name == "backups"
        with sqlite3.connect(backup) as conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'snapshots'").fetchone()
    finally:
        sources_runtime.set_store(None)
        await store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_task_fails_cleanly_without_a_store(repo: Repository) -> None:
    sources_runtime.set_store(None)
    result = await SourcesBackfillHandler(repo, data_dir=None).handle(SourcesBackfillPayload())
    assert result.success is False and result.error
