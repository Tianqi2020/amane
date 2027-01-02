"""来源库回填: 抓取时间怎么补 (任务记录 / 旧 NFO 导入 / 无任务记录)、归档导入、幂等、取代链、任务外壳."""

import asyncio
import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.db import raw_archive
from amane.db.models import Resource, TaskType
from amane.db.repository import Repository
from amane.handlers import SourcesBackfillHandler, SourcesBackfillPayload
from amane.handlers import sources_backfill as handler_module
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, backfill
from amane.sources import runtime as sources_runtime
from amane.sources.backfill import (
    BackfillItem,
    ScrapeRecord,
    SupersededBeforeFetched,
    check_superseded_after_fetched,
    detail_url_of,
    infer_fetch_time,
    item_from_archive_row,
    scrape_record_from_task,
    write_snapshots,
)
from amane.sources.store import TIME_BASIS_ARCHIVE, TIME_BASIS_IMPORT_INFERRED, TIME_BASIS_TASK, decode_payload
from tests.helpers import wait_until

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


def test_scrape_record_extraction_uses_ok_outcomes_rescue_report_and_legacy_flag() -> None:
    result = {
        "metadata_id": 7,
        "outcomes": [
            {"site": "dmm", "outcome": "ok"},
            {"site": "javbus", "outcome": "cache_hit"},
            {"site": "javdb", "outcome": "failed"},
        ],
        "rescue_sources": ["wayback_dmm", "wayback_x", "wayback_y", "wayback_z", "wayback_w"],
        "rescue_report": [
            {"site": "wayback_dmm", "key": "wayback_dmm", "status": "accepted"},
            {"site": "wayback_x", "key": "wayback_x:jp", "status": "unused"},
            {"site": "wayback_y", "key": "wayback_y", "status": "not_found"},
            {"site": "wayback_z", "key": "wayback_z", "status": "failed"},
            {"site": "wayback_w", "key": "wayback_w", "status": "timeout"},
            {"site": "wayback_v", "key": "wayback_v", "status": "discarded"},
        ],
    }
    got = scrape_record_from_task(3, NAIVE_JAN1, NAIVE_JAN2, {"legacy_nfo": True}, result)
    assert got is not None
    metadata_id, record = got
    assert metadata_id == 7 and record.task_id == 3 and record.legacy_nfo
    # 只有真拿到快照的兜底站 (accepted / unused) 才算「真抓到」; 请求过但没找到 / 失败 / 超时的不算
    assert record.fetched_sites == {"dmm", "wayback_dmm", "wayback_x:jp"}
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
    # 小问题: 归档行里的任务号只当记录, 不填 task_id (现在的任务表不一定认), 原值写进 note
    assert item.task_id is None and "任务号 9" in (item.note or "")
    actor = item_from_archive_row({**row, "kind": "actor", "subject": "某演员"})
    assert actor is not None and (actor.subject_kind, actor.actor_id, actor.metadata_id) == ("actor", 4, None)
    # 演员的对象键是 actor_id (字符串), 不是展示名: 改名、合并后取代链不断
    assert actor.subject_key == "4" and "展示名" not in (actor.note or "")
    nameonly = item_from_archive_row({**row, "kind": "actor", "subject": "某演员", "subject_id": None})
    assert nameonly is not None and nameonly.subject_key == "某演员" and "展示名" in (nameonly.note or "")
    assert nameonly.actor_id is None
    assert item.subject_key == "AAA-001"  # 影片仍用番号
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


def _assert_no_early_supersession(rows: list[dict]) -> None:
    """不变量: 任何行的 ``superseded_at`` 都不早于它自己的 ``fetched_at``; 同键最多一条当前行."""
    for row in rows:
        if row["superseded_at"] is not None:
            assert datetime.fromisoformat(row["superseded_at"]) >= datetime.fromisoformat(row["fetched_at"]), row
    keys = [
        (r["subject_kind"], r["subject_key"], r["site_key"], r["detail_url"])
        for r in rows
        if r["superseded_by"] is None
    ]
    assert len(keys) == len(set(keys))


async def _live(store: SourcesStore, title: str, when: datetime, url: str = "https://x.test/d/1") -> None:
    obs = SiteObservation(key="dmm", payload=_snap(title), detail_url=url, fetched_at=when, pages=[], duration_ms=1)
    await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[obs])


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
async def test_r6_backfill_newer_than_live_current_never_supersedes_before_its_own_fetch_time(
    store: SourcesStore,
) -> None:
    """复现 R6: 回填项的抓取时间 (UPDATED) 晚于实时当前行 (T2): 它被当前行取代的时间不能是 T2 (早于自己的抓取时间)."""
    await _live(store, "实时", T2)
    counts = await write_snapshots(store, [_item("较晚的回填", UPDATED, TIME_BASIS_IMPORT_INFERRED)])
    assert counts.total_written == 1
    rows = await _rows(store)
    _assert_no_early_supersession(rows)
    backfilled = next(r for r in rows if r["source"] == "backfill")
    live = next(r for r in rows if r["source"] != "backfill")
    assert live["superseded_by"] is None  # 实时当前行保持当前行 (回填从不顶替实时观测)
    assert backfilled["superseded_by"] == live["id"] and backfilled["superseded_at"] == "2026-12-11T08:00:00+00:00"


@pytest.mark.asyncio
async def test_newer_backfill_supersedes_an_older_backfill_current_row(store: SourcesStore) -> None:
    """同键的当前行是回填行、新项更晚: 新项成为当前行, 旧回填行被取代 (和 append_row(key=...) 一样); 更早的新项排到当前行之下."""
    await write_snapshots(store, [_item("旧回填", T1, TIME_BASIS_TASK, task_id=1)])
    await write_snapshots(store, [_item("新回填", T2, TIME_BASIS_TASK, task_id=2)])
    rows = await _rows(store)
    by_title = {decode_payload(r["payload"])["title"]: r for r in rows}
    assert by_title["新回填"]["superseded_by"] is None
    assert (by_title["旧回填"]["superseded_by"], by_title["旧回填"]["superseded_at"]) == (
        by_title["新回填"]["id"],
        "2026-12-10T10:00:00+00:00",
    )
    _assert_no_early_supersession(rows)
    await write_snapshots(store, [_item("更旧的", datetime(2026, 12, 1, tzinfo=UTC), TIME_BASIS_TASK, task_id=0)])
    rows = await _rows(store)
    by_title = {decode_payload(r["payload"])["title"]: r for r in rows}
    assert by_title["新回填"]["superseded_by"] is None
    assert by_title["更旧的"]["superseded_by"] == by_title["新回填"]["id"]
    assert by_title["更旧的"]["superseded_at"] == "2026-12-10T10:00:00+00:00"  # 取两者抓取时间较晚者
    _assert_no_early_supersession(rows)
    again = await write_snapshots(
        store,
        [
            _item("新回填", T2, TIME_BASIS_TASK, task_id=2),
            _item("旧回填", T1, TIME_BASIS_TASK, task_id=1),
            _item("更旧的", datetime(2026, 12, 1, tzinfo=UTC), TIME_BASIS_TASK, task_id=0),
        ],
    )
    assert again.total_written == 0 and len(await _rows(store)) == 3  # 幂等


@pytest.mark.asyncio
async def test_superseded_invariant_check_rolls_the_batch_back(store: SourcesStore) -> None:
    await write_snapshots(store, [_item("甲", T1, TIME_BASIS_TASK)])
    conn = await store.connection()
    await conn.execute("UPDATE snapshots SET superseded_at = '2000-01-01T00:00:00+00:00', superseded_by = 0")
    await conn.commit()
    ids = [r["id"] for r in await _rows(store)]
    with pytest.raises(SupersededBeforeFetched):
        await check_superseded_after_fetched(conn, ids)
    await check_superseded_after_fetched(conn, [])  # 没碰过的行不查


@pytest.mark.asyncio
async def test_r7_archive_rows_with_a_known_hash_in_the_key_history_are_skipped(store: SourcesStore) -> None:
    """复现 R7: 同键历史里已有相同哈希 (实时观测记过的旧版本 / 当前版本), 归档里的同内容行不再导入一遍."""
    await _live(store, "版本一", T1)
    await _live(store, "版本二", T2)  # 一被二取代
    before = await _rows(store)
    counts = await write_snapshots(
        store,
        [
            _item("版本一", datetime(2026, 12, 9, 12, 0, tzinfo=UTC), TIME_BASIS_ARCHIVE),  # 与已被取代的实时行同内容
            _item("版本二", datetime(2026, 12, 10, 12, 0, tzinfo=UTC), TIME_BASIS_ARCHIVE),  # 与当前行同内容
            _item("版本零", datetime(2026, 12, 8, 12, 0, tzinfo=UTC), TIME_BASIS_ARCHIVE),  # 真正没记过的
        ],
    )
    assert counts.duplicates == 2 and counts.written == {TIME_BASIS_ARCHIVE: 1}
    rows = await _rows(store)
    assert len(rows) == len(before) + 1
    zero = next(r for r in rows if decode_payload(r["payload"])["title"] == "版本零")
    assert zero["time_basis"] == TIME_BASIS_ARCHIVE
    _assert_no_early_supersession(rows)


@pytest.mark.asyncio
async def test_detail_url_is_normalized_so_search_position_does_not_split_the_key(store: SourcesStore) -> None:
    assert detail_url_of({"source_url": "https://x.test/d/1?i3_ref=search&i3_ord=4"}) == "https://x.test/d/1"
    assert detail_url_of({"source_url": None}) == "" and detail_url_of({}) == ""
    await _live(store, "实时", T2, "https://x.test/d/1?i3_ord=9")
    counts = await write_snapshots(
        store,
        [
            BackfillItem(
                "movie",
                "AAA-001",
                "dmm",
                _snap("更早的归档", "https://x.test/d/1?i3_ord=3"),
                datetime(2026, 12, 1, tzinfo=UTC),
                TIME_BASIS_ARCHIVE,
                detail_url="https://x.test/d/1?i3_ord=3",  # 即使调用方没规范化, 写入也按规范化后的键
            )
        ],
    )
    assert counts.total_written == 1
    rows = await _rows(store)
    assert {r["detail_url"] for r in rows} == {"https://x.test/d/1"}
    assert [r["superseded_by"] is None for r in rows].count(True) == 1
    _assert_no_early_supersession(rows)


@pytest.mark.asyncio
async def test_compression_runs_off_the_event_loop_thread(store: SourcesStore, monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[str] = []
    real = backfill.encode_payload

    def spy(payload: Any) -> Any:
        threads.append(threading.current_thread().name)
        return real(payload)

    monkeypatch.setattr(backfill, "encode_payload", spy)
    await write_snapshots(store, [_item("甲", T1, TIME_BASIS_TASK)])
    assert threads and all(name != threading.main_thread().name for name in threads)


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


@pytest.mark.asyncio(loop_scope="function")
async def test_task_reads_archive_jsonl_off_the_event_loop_thread(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    archive = data / "archive"
    archive.mkdir(parents=True)
    row = {
        "archived_at": "2026-12-02T00:00:00+00:00",
        "kind": "metadata",
        "subject_id": 1,
        "subject": "AAA-001",
        "site": "dmm",
        "reason": "overwritten",
        "payload": _snap("归档"),
    }
    (archive / "raw-snapshots-202612.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    threads: list[str] = []
    real = handler_module.read_archive_rows

    def spy(directory: Path) -> Iterator[Any]:
        for item in real(directory):
            threads.append(threading.current_thread().name)
            yield item

    monkeypatch.setattr(handler_module, "read_archive_rows", spy)
    store = SourcesStore(data / SOURCES_DB_NAME)
    sources_runtime.set_store(store)
    try:
        result = await SourcesBackfillHandler(repo, data_dir=data).handle(SourcesBackfillPayload())
        assert result.success and result.result is not None and result.result.archive_rows == 1
    finally:
        sources_runtime.set_store(None)
        await store.close()
    assert threads and all(name != threading.main_thread().name for name in threads)


# ---------------------------------------------------------------- Resource 回填 (resource_fetches)


def _w(task_id: int, start: datetime, end: datetime) -> backfill.TaskWindow:
    return backfill.TaskWindow(task_id, start, end)


def _hours(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 10, hour, minute, tzinfo=UTC)


def test_task_window_index_finds_only_containing_windows() -> None:
    index = backfill.TaskWindowIndex(
        [_w(1, _hours(9), _hours(10)), _w(2, _hours(9, 30), _hours(9, 40)), _w(3, _hours(12), _hours(13))]
    )
    assert [w.task_id for w in index.find(_hours(9, 45))] == [1]
    assert sorted(w.task_id for w in index.find(_hours(9, 35))) == [1, 2]  # 重叠
    assert index.find(_hours(11)) == [] and index.find(_hours(8)) == []
    assert [w.task_id for w in index.find(_hours(10))] == [1]  # 结束时刻含在内
    assert backfill.task_window_from_task(5, None, _hours(1)) is None


def test_resource_items_current_only_uses_task_when_exactly_one_window_matches() -> None:
    index = backfill.TaskWindowIndex(
        [_w(7, _hours(9), _hours(10)), _w(8, _hours(14), _hours(15)), _w(9, _hours(14), _hours(16))]
    )
    inside = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="h1",
        size=10,
        mime_type="image/jpeg",
        meta={},
        downloaded_at=_hours(9, 30),
        windows=index,
    )
    (item,) = inside
    assert (item.outcome, item.time_basis, item.task_id, item.sha256, item.size, item.prior_sha256) == (
        "ok",
        TIME_BASIS_TASK,
        7,
        "h1",
        10,
        None,
    )
    none = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="h1",
        size=10,
        mime_type="video/mp4",
        meta=None,
        downloaded_at=_hours(12),
        windows=index,
    )
    assert (none[0].time_basis, none[0].task_id, none[0].note, none[0].kind) == (
        TIME_BASIS_IMPORT_INFERRED,
        None,
        backfill.NO_TASK_NOTE,
        "video",
    )
    overlap = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="h1",
        size=10,
        mime_type=None,
        meta={},
        downloaded_at=_hours(14, 30),
        windows=index,
    )
    assert (overlap[0].time_basis, overlap[0].task_id, overlap[0].note) == (
        TIME_BASIS_IMPORT_INFERRED,
        None,
        backfill.OVERLAP_NOTE,
    )


def test_resource_items_history_and_sr_legacy_each_get_a_row_with_prior_hash() -> None:
    meta = {
        "history": [
            {
                "content_hash": "v1",
                "size": 1,
                "downloaded_at": "2026-12-01T00:00:00+00:00",
                "replaced_at": "2026-12-03T00:00:00+00:00",
                "reason": "local_missing",
            },
            {
                "content_hash": "v2",
                "size": 2,
                "downloaded_at": "2026-12-03T00:00:00+00:00",
                "replaced_at": "2026-12-05T00:00:00+00:00",
                "reason": "remote_changed",
                "content_unchanged": True,
            },
        ],
        "sr_legacy": {"file": {"sha256": "srprod"}, "archived_at": "2026-12-06T00:00:00+00:00"},
    }
    items = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="v3",
        size=3,
        mime_type="image/jpeg",
        meta=meta,
        downloaded_at=datetime(2026, 12, 5, tzinfo=UTC),
        windows=backfill.TaskWindowIndex(),
    )
    got = [(i.fetched_at.day, i.outcome, i.sha256, i.prior_sha256) for i in items]
    assert got == [
        (1, "ok", "v1", None),
        (3, "redownloaded", "v2", "v1"),
        (5, "content_unchanged", "v3", "v2"),
        (6, "restored", "v3", "srprod"),
    ]
    assert all(i.time_basis == TIME_BASIS_IMPORT_INFERRED for i in items)
    assert '"reason": "local_missing"' in json.dumps(items[1].detail)


def test_resource_items_no_restored_row_while_the_legacy_marker_is_still_there() -> None:
    """(fork) 取回原图没做完 (``sr`` 标记还在、没有 ``file``): 盘上仍是超分结果, 不记 ``restored``."""
    meta = {
        "sr": {"scale": 2},
        "sr_legacy": {"file": {"sha256": "srprod"}, "archived_at": "2026-12-06T00:00:00+00:00"},
    }
    items = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="srprod",
        size=3,
        mime_type="image/jpeg",
        meta=meta,
        downloaded_at=datetime(2026, 12, 5, tzinfo=UTC),
        windows=backfill.TaskWindowIndex(),
    )
    assert "restored" not in [i.outcome for i in items]


def test_resource_items_sr_marker_sha_rules() -> None:
    index = backfill.TaskWindowIndex()
    base = {
        "url": "https://s/a.jpg",
        "size": 5,
        "mime_type": "image/jpeg",
        "downloaded_at": _hours(1),
        "windows": index,
    }
    with_src = backfill.resource_items(
        content_hash="product", meta={"sr": {"file": {"path": "p"}, "src_sha256": "orig"}}, **base
    )
    assert with_src[0].sha256 == "orig"
    legacy = backfill.resource_items(content_hash="product", meta={"sr": {"scale": 2}}, **base)
    assert legacy[0].sha256 is None and backfill.SR_UNKNOWN_NOTE in (legacy[0].note or "")


def _ritem(
    when: datetime, outcome: str = "ok", sha: str = "h", url: str = "https://s/a.jpg"
) -> backfill.ResourceBackfillItem:
    return backfill.ResourceBackfillItem(
        url=url, fetched_at=when, time_basis=TIME_BASIS_IMPORT_INFERRED, outcome=outcome, sha256=sha
    )


async def _rrows(store: SourcesStore, url: str | None = None) -> list[dict]:
    return await ao.history_rows(await store.connection(), "resource_fetches", {"url": url} if url else None)


@pytest.mark.asyncio
async def test_write_resource_fetches_chain_and_idempotent(store: SourcesStore) -> None:
    items = [
        _ritem(_hours(3), "redownloaded", "v2"),
        _ritem(_hours(1), "ok", "v1"),
        _ritem(_hours(5), "restored", "v3"),
    ]
    first = await backfill.write_resource_fetches(store, items)
    assert first.total_written == 3 and first.duplicates == 0
    rows = sorted(await _rrows(store), key=lambda r: r["fetched_at"])
    assert [r["superseded_by"] for r in rows] == [rows[1]["id"], rows[2]["id"], None]
    assert rows[0]["superseded_at"] == rows[1]["fetched_at"]
    again = await backfill.write_resource_fetches(store, items)
    assert again.total_written == 0 and again.duplicates == 3 and len(await _rrows(store)) == 3


@pytest.mark.asyncio
async def test_write_resource_fetches_slots_old_rows_before_a_live_observation(store: SourcesStore) -> None:
    await store.record_resource_fetch(url="https://s/a.jpg", outcome="unchanged", method="HEAD", fetched_at=_hours(20))
    await backfill.write_resource_fetches(store, [_ritem(_hours(1)), _ritem(_hours(3), "redownloaded", "v2")])
    rows = sorted(await _rrows(store), key=lambda r: r["fetched_at"])
    assert [r["outcome"] for r in rows] == ["ok", "redownloaded", "unchanged"]
    # 链按 (网址, 方法): 回填的两条 GET 自成一链 (最新的 GET 是当前行), 实时的 HEAD 核对是另一条链的当前行, 不顶替任何 GET
    assert [r["superseded_by"] is None for r in rows] == [False, True, True]
    for r in rows:
        if r["superseded_at"] is not None:
            assert datetime.fromisoformat(r["superseded_at"]) >= datetime.fromisoformat(r["fetched_at"])


@pytest.mark.asyncio
async def test_n2_backfill_skips_a_download_the_live_row_already_recorded(store: SourcesStore) -> None:
    """N2: 同网址已有实时 GET 行, 哈希相同且回填时间不晚于它 (或差 1 秒内): 跳过, 不顶替实时行, 重跑也不新增."""
    url = "https://s/a.jpg"
    live_at = _hours(10).replace(microsecond=0)
    live_id = await store.record_resource_fetch(url=url, outcome="ok", sha256="h", fetched_at=live_at)
    items = [
        _ritem(live_at - timedelta(hours=2), "ok", "h"),  # 比实时行早, 同哈希
        _ritem(live_at + timedelta(milliseconds=900), "ok", "h"),  # 晚不到 1 秒, 同哈希
        _ritem(live_at.replace(microsecond=0), "redownloaded", "h"),  # 同一秒
    ]
    result = await backfill.write_resource_fetches(store, items)
    assert result.total_written == 0 and result.duplicates == 3
    rows = await _rrows(store, url)
    assert [(r["id"], r["superseded_by"]) for r in rows] == [(live_id, None)]
    assert (await backfill.write_resource_fetches(store, items)).total_written == 0


@pytest.mark.asyncio
async def test_n2_tie_with_different_hash_keeps_the_live_row_current(store: SourcesStore) -> None:
    """哈希不同 (真有别的版本) 且时间截到秒后与实时行打平: 回填行排前、被实时行取代, 实时行仍是当前行."""
    url = "https://s/b.jpg"
    live_at = _hours(10).replace(microsecond=0)
    live_id = await store.record_resource_fetch(url=url, outcome="redownloaded", sha256="live", fetched_at=live_at)
    old = _ritem(live_at.replace(microsecond=999000), "ok", "older", url=url)  # 截到秒后与实时行同一秒
    result = await backfill.write_resource_fetches(store, [old])
    assert result.total_written == 1
    rows = {r["sha256"]: r for r in await _rrows(store, url)}
    assert rows["live"]["id"] == live_id and rows["live"]["superseded_by"] is None
    assert rows["older"]["superseded_by"] == live_id
    assert datetime.fromisoformat(rows["older"]["superseded_at"]) >= datetime.fromisoformat(rows["older"]["fetched_at"])


@pytest.mark.asyncio(loop_scope="function")
async def test_task_backfills_resources_with_task_basis_and_is_idempotent(repo: Repository, tmp_path: Path) -> None:

    task_id = await _scrape(repo, 1, ["dmm"])
    done = await repo.get_task(task_id)
    assert done is not None and done.started_at is not None
    inside = done.started_at.replace(tzinfo=UTC) if done.started_at.tzinfo is None else done.started_at
    async with repo._session() as session:
        session.add_all(
            [
                Resource(
                    url="https://s/in-task.jpg",
                    file_path="aa/1",
                    content_hash="h1",
                    size=1,
                    mime_type="image/jpeg",
                    downloaded_at=inside,
                ),
                Resource(
                    url="https://s/old.jpg",
                    file_path="aa/2",
                    content_hash="h3",
                    size=3,
                    mime_type="image/jpeg",
                    downloaded_at=datetime(2026, 1, 1, tzinfo=UTC),
                    meta={
                        "history": [
                            {
                                "content_hash": "h2",
                                "size": 2,
                                "downloaded_at": "2025-12-01T00:00:00+00:00",
                                "replaced_at": "2026-01-01T00:00:00+00:00",
                                "reason": "local_missing",
                            }
                        ],
                        "sr_legacy": {"file": {"sha256": "sr"}, "archived_at": "2026-01-02T00:00:00+00:00"},
                    },
                ),
                Resource(url="derived:abc:crop:0.7", file_path="aa/3", content_hash="d"),
                Resource(url="/api/resources/xyz", file_path="aa/4", content_hash="e"),
            ]
        )
        await session.commit()
    data = tmp_path / "data"
    data.mkdir()
    pages = RawPageStore(data / RAW_PAGES_DB_NAME)
    store = SourcesStore(data / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    try:
        handler = SourcesBackfillHandler(repo, data_dir=data)
        first = await handler.handle(SourcesBackfillPayload())
        assert first.success and first.result is not None
        r = first.result
        assert (r.resources_scanned, r.resource_rows_seen, r.resource_written, r.resource_duplicates) == (2, 4, 4, 0)
        assert r.resource_written_by_basis == {"import_inferred": 3, "task": 1}
        assert r.resource_totals_by_basis == r.resource_written_by_basis
        by_url = {u: await _rrows(store, u) for u in ("https://s/in-task.jpg", "https://s/old.jpg")}
        (in_task,) = by_url["https://s/in-task.jpg"]
        assert (in_task["time_basis"], in_task["task_id"], in_task["outcome"], in_task["sha256"]) == (
            "task",
            task_id,
            "ok",
            "h1",
        )
        old = sorted(by_url["https://s/old.jpg"], key=lambda x: x["fetched_at"])
        assert [(x["outcome"], x["sha256"], x["prior_sha256"]) for x in old] == [
            ("ok", "h2", None),
            ("redownloaded", "h3", "h2"),
            ("restored", "h3", "sr"),
        ]
        assert sum(1 for x in old if x["superseded_by"] is None) == 1 and old[-1]["superseded_by"] is None
        assert not await _rrows(store, "derived:abc:crop:0.7")

        second = await handler.handle(SourcesBackfillPayload())
        assert second.result is not None
        assert second.result.resource_written == 0 and second.result.resource_duplicates == 4
        assert len(await _rrows(store)) == 4
    finally:
        sources_runtime.set_store(None)
        await store.close()
        await pages.close()


def test_overlapping_tasks_are_narrowed_by_the_subject_that_references_the_url() -> None:
    movie1, movie2, actor1 = ("movie", 1), ("movie", 2), ("actor", 9)
    index = backfill.TaskWindowIndex(
        [
            backfill.TaskWindow(1, _hours(9), _hours(11), movie1),
            backfill.TaskWindow(2, _hours(9), _hours(11), movie2),
            backfill.TaskWindow(3, _hours(9), _hours(11), actor1),
            backfill.TaskWindow(4, _hours(9), _hours(11), None),  # 如整理任务: 没有对象
        ]
    )
    base = {
        "url": "https://s/a.jpg",
        "content_hash": "h",
        "size": 1,
        "mime_type": None,
        "meta": {},
        "downloaded_at": _hours(10),
        "windows": index,
    }
    only_one = backfill.resource_items(subjects={movie2}, **base)[0]
    assert (only_one.time_basis, only_one.task_id, only_one.note) == (TIME_BASIS_TASK, 2, backfill.NARROWED_NOTE)
    shared = backfill.resource_items(subjects={movie1, movie2}, **base)[0]  # 两部片都引用它: 分不清
    assert (shared.time_basis, shared.task_id, shared.note) == (TIME_BASIS_IMPORT_INFERRED, None, backfill.OVERLAP_NOTE)
    unknown = backfill.resource_items(**base)[0]  # 没有任何对象引用这个网址
    assert (unknown.time_basis, unknown.task_id) == (TIME_BASIS_IMPORT_INFERRED, None)
    assert backfill.resource_items(subjects={("movie", 99)}, **base)[0].task_id is None  # 引用它的对象没有重叠任务


def test_url_subjects_collect_urls_from_snapshots_and_task_subjects_from_results() -> None:
    urls = backfill.UrlSubjects()
    urls.add_snapshots(
        "movie",
        5,
        {
            "dmm": {
                "thumb_urls": ["https://s/t.jpg"],
                "extrafanart": ["https://s/e1.jpg"],
                "extrafanart_urls": {"dmm": ["https://s/e2.jpg"]},
            },
            "javbus": {"poster_urls": ["https://s/p.jpg", 3], "title": "x"},
            "broken": "not a mapping",
        },
    )
    urls.add_snapshots("actor", 7, {"gfriends": {"image_urls": ["https://s/t.jpg"]}})
    assert urls.of("https://s/t.jpg") == {("movie", 5), ("actor", 7)}
    assert urls.of("https://s/e1.jpg") == urls.of("https://s/e2.jpg") == {("movie", 5)}
    assert urls.of("https://s/p.jpg") == {("movie", 5)} and urls.of("https://s/none.jpg") == frozenset()
    assert backfill.window_subject("scrape", {"metadata_id": 3}) == ("movie", 3)
    assert backfill.window_subject("actor_scrape", {"actor_id": 4}) == ("actor", 4)
    assert backfill.window_subject("organize", {"metadata_id": 3}) is None
    assert backfill.window_subject("scrape", None) is None


@pytest.mark.asyncio
async def test_backfill_dedups_snapshots_that_differ_only_in_tracking_params(store: SourcesStore) -> None:
    """清理建议 4: 回填去重按规范化后的 source_url 比较; 正文与落库的 payload_sha256 不变. 部署后同内容的快照 (网址不再带跟踪参数) 不重复记."""
    live = {"number": "AAA-001", "title": "T", "source_url": "https://dmm.test/d/?id=abc"}
    await store.record_observations(
        subject_kind="movie",
        subject_key="AAA-001",
        observations=[SiteObservation(key="dmm", payload=live, detail_url=live["source_url"], fetched_at=_hours(5))],
    )
    old_payload = {**live, "source_url": "https://dmm.test/d/?id=abc&i3_ref=search&i3_ord=3"}
    items = [
        BackfillItem(
            subject_kind="movie",
            subject_key="AAA-001",
            site_key="dmm",
            payload=old_payload,
            fetched_at=_hours(2),
            time_basis=TIME_BASIS_IMPORT_INFERRED,
            detail_url=old_payload["source_url"],
        )
    ]
    result = await backfill.write_snapshots(store, items)
    assert result.total_written == 0 and result.duplicates == 1
    rows = await ao.history_rows(await store.connection(), "snapshots")
    assert len(rows) == 1 and rows[0]["payload_sha256"] == raw_archive.payload_sha256(live)


def test_history_entry_without_downloaded_at_is_import_inferred_even_inside_a_task_window() -> None:
    """小问题: 历史条目没记下载时间、时刻是推断的: 即使落在某个任务窗口里也记 import_inferred, 不填任务号."""
    windows = backfill.TaskWindowIndex([_w(7, _hours(0), _hours(23))])
    items = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="v2",
        size=2,
        mime_type="image/jpeg",
        meta={"history": [{"content_hash": "v1", "size": 1, "replaced_at": "2026-12-01T12:00:00+00:00"}]},
        downloaded_at=_hours(10),
        windows=windows,
    )
    old, current = items
    assert (old.time_basis, old.task_id) == (TIME_BASIS_IMPORT_INFERRED, None)
    assert backfill.NO_DOWNLOAD_TIME_NOTE in (old.note or "")
    assert (current.time_basis, current.task_id) == ("task", 7)


def test_url_subjects_register_only_wanted_urls_and_expose_a_unique_owner() -> None:
    """建议 7 + 小问题: 只登记 resources 里有的网址; 只有一个对象引用时给出对象与 (唯一的) 站点."""
    urls = backfill.UrlSubjects({"https://s/a.jpg", "https://s/shared.jpg"})
    urls.add_snapshots(
        "movie", 5, {"dmm": {"thumb_urls": ["https://s/a.jpg", "https://s/never-downloaded.jpg"]}}, key="AAA-001"
    )
    urls.add_snapshots("movie", 5, {"dmm": {"thumb_urls": ["https://s/shared.jpg"]}}, key="AAA-001")
    urls.add_snapshots("actor", 7, {"gfriends": {"image_urls": ["https://s/shared.jpg"]}}, key="7")
    assert len(urls) == 2 and urls.of("https://s/never-downloaded.jpg") == frozenset()
    owner = urls.unique("https://s/a.jpg")
    assert owner is not None
    who, site = owner
    assert (who.kind, who.id, who.key, site) == ("movie", 5, "AAA-001", "dmm")
    assert urls.unique("https://s/shared.jpg") is None  # 两个对象引用: 不猜
    items = backfill.resource_items(
        url="https://s/a.jpg",
        content_hash="h",
        size=1,
        mime_type="image/jpeg",
        meta=None,
        downloaded_at=_hours(1),
        windows=backfill.TaskWindowIndex(),
        owner=owner,
    )
    assert (
        items[0].subject_kind,
        items[0].subject_key,
        items[0].metadata_id,
        items[0].actor_id,
        items[0].site_key,
    ) == (
        "movie",
        "AAA-001",
        5,
        None,
        "dmm",
    )


@pytest.mark.asyncio
async def test_cancel_while_reading_archive_is_not_masked_by_close_value_error(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """小问题: 取消时读归档的线程还没返回, 关生成器会抛 ValueError; 它不能盖掉取消异常."""

    data = tmp_path / "data"
    (data / "archive").mkdir(parents=True)
    entered, release = threading.Event(), threading.Event()

    def blocking(directory: Path) -> Iterator[Any]:
        entered.set()
        release.wait(10)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(handler_module, "read_archive_rows", blocking)
    store = SourcesStore(data / SOURCES_DB_NAME)
    sources_runtime.set_store(store)
    try:
        task = asyncio.create_task(SourcesBackfillHandler(repo, data_dir=data).handle(SourcesBackfillPayload()))
        await wait_until(entered.is_set)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
    finally:
        sources_runtime.set_store(None)
        await store.close()
