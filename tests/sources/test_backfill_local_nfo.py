"""SOURCES_BACKFILL 的站点过滤、刮削来历时间回退与 ``read_nfo_files`` 步骤 (存量旧 NFO 快照补录)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.db.models import TaskType
from amane.db.repos import StageEntry
from amane.db.repository import Repository
from amane.handlers import SourcesBackfillHandler, SourcesBackfillPayload
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.backfill import ScrapeRecord, infer_fetch_time

AT = datetime(2026, 12, 12, 4, 29, tzinfo=UTC)
UPDATED = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
NFO = "<movie><num>AAA-001</num><title>AAA-001 标题</title><plot>简介</plot></movie>"
NFO_CHANGED = "<movie><num>AAA-001</num><title>AAA-001 改过的标题</title><plot>简介</plot></movie>"


def _raw(**extra: Any) -> dict[str, Any]:
    return {
        "local_nfo": {"number": "AAA-001", "title": "标题"},
        "javbus": {"number": "AAA-001", "title": "处理后的标题", "source_url": "https://javbus.test/1"},
        **extra,
    }


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    pages = RawPageStore(data / RAW_PAGES_DB_NAME)
    sources = SourcesStore(data / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(sources)
    yield sources
    sources_runtime.set_store(None)
    await sources.close()
    await pages.close()


async def _rows(store: SourcesStore, table: str = "snapshots") -> list[dict]:
    return await ao.history_rows(await store.connection(), table)


# ---------------------------------------------------------------- 时间回退


@pytest.mark.parametrize(
    ("records", "stage", "expected_basis", "expected_task", "note_part"),
    [
        pytest.param(
            [ScrapeRecord(7, AT, frozenset(), True)],
            (AT.replace(day=1), 3),
            "import_inferred",
            7,
            "旧 NFO 导入任务 #7",
            id="有任务记录优先",
        ),
        pytest.param([], (AT, 11960), "import_inferred", 11960, "刮削来历 legacy_nfo 阶段 #11960", id="只有来历"),
        pytest.param([], (AT, None), "import_inferred", None, "刮削来历 legacy_nfo 阶段", id="来历没有任务号"),
        pytest.param([], None, "import_inferred", None, "无任务记录", id="什么都没有退回更新时间"),
        pytest.param(
            [ScrapeRecord(7, AT, frozenset({"javdb"}), False)],
            (AT, 5),
            "import_inferred",
            5,
            "刮削来历",
            id="有任务但都不是旧 NFO 导入",
        ),
    ],
)
def test_local_nfo_time_falls_back_to_provenance_stage(
    records: list[ScrapeRecord],
    stage: tuple[datetime, int | None] | None,
    expected_basis: str,
    expected_task: int | None,
    note_part: str,
) -> None:
    when = infer_fetch_time(records, "local_nfo", {"number": "AAA-001"}, UPDATED, stage)
    assert when.time_basis == expected_basis and when.task_id == expected_task
    assert when.note is not None and note_part in when.note
    if note_part == "无任务记录":
        assert when.fetched_at == UPDATED
    elif "旧 NFO 导入任务" not in note_part:
        assert when.fetched_at == AT


def test_provenance_stage_does_not_touch_other_sites() -> None:
    when = infer_fetch_time([], "javbus", {"number": "AAA-001"}, UPDATED, (AT, 9))
    assert when.fetched_at == UPDATED and when.note == "无任务记录"


# ---------------------------------------------------------------- 站点过滤与幂等


async def _movie(repo: Repository, *, with_stage: bool) -> int:
    meta = await repo.upsert_metadata("AAA-001", title="T", raw=_raw())
    assert meta.id is not None
    if with_stage:
        await repo.record_provenance(
            meta.id, code_version="x", task_id=11960, stages={"legacy_nfo": StageEntry(fingerprint="f", values={})}
        )
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_site_keys_limit_what_is_written_and_rerun_is_idempotent(repo: Repository, store: SourcesStore) -> None:
    await _movie(repo, with_stage=True)
    handler = SourcesBackfillHandler(repo, data_dir=None)
    payload = SourcesBackfillPayload(site_keys=["local_nfo"], include_archive=False, include_resources=False)

    first = await handler.handle(payload)
    assert first.result is not None
    assert (first.result.written, first.result.snapshots_seen) == (1, 1)
    rows = await _rows(store)
    assert [r["site_key"] for r in rows] == ["local_nfo"]  # javbus 的处理后版本没进第一层
    assert rows[0]["task_id"] == 11960 and rows[0]["time_basis"] == "import_inferred"
    assert "legacy_nfo 阶段" in rows[0]["note"]

    second = await handler.handle(payload)
    assert second.result is not None and second.result.written == 0 and second.result.duplicates == 1
    assert len(await _rows(store)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_site_name_matches_all_language_keys_and_metadata_ids_narrow(
    repo: Repository, store: SourcesStore
) -> None:
    raw = _raw(
        **{"r18dev:jp": {"number": "AAA-001", "title": "日"}, "r18dev:zh_cn": {"number": "AAA-001", "title": "中"}}
    )
    first = await repo.upsert_metadata("AAA-001", title="T", raw=raw)
    other = await repo.upsert_metadata("BBB-002", title="T", raw={"r18dev:jp": {"number": "BBB-002", "title": "他"}})
    assert first.id is not None and other.id is not None
    handler = SourcesBackfillHandler(repo, data_dir=None)
    result = await handler.handle(
        SourcesBackfillPayload(
            site_keys=["r18dev"], metadata_ids=[first.id], include_archive=False, include_resources=False
        )
    )
    assert result.result is not None and result.result.written == 2
    assert {(r["subject_key"], r["site_key"]) for r in await _rows(store)} == {
        ("AAA-001", "r18dev:jp"),
        ("AAA-001", "r18dev:zh_cn"),
    }
    assert other.id not in {r["metadata_id"] for r in await _rows(store)}


@pytest.mark.asyncio(loop_scope="function")
async def test_include_flags_skip_archive_and_resources(repo: Repository, store: SourcesStore, tmp_path: Path) -> None:
    await _movie(repo, with_stage=False)
    data = tmp_path / "data"
    (data / "archive").mkdir()
    (data / "archive" / "raw-snapshots-202612.jsonl").write_text(
        '{"archived_at":"2026-12-02T00:00:00+00:00","kind":"metadata","subject":"AAA-001","site":"dmm","payload":{"number":"AAA-001","title":"旧"}}\n',
        encoding="utf-8",
    )
    handler = SourcesBackfillHandler(repo, data_dir=data)
    skipped = await handler.handle(SourcesBackfillPayload(include_archive=False, include_resources=False))
    assert skipped.result is not None and skipped.result.archive_rows == 0 and skipped.result.resources_scanned == 0
    included = await handler.handle(SourcesBackfillPayload(site_keys=["dmm"], include_resources=False))
    assert included.result is not None and included.result.archive_rows == 1 and included.result.written == 1


# ---------------------------------------------------------------- read_nfo_files


async def _with_file(repo: Repository, tmp_path: Path, text: str | None, *, library_exists: bool = True) -> int:
    root = tmp_path / "lib"
    if library_exists:
        root.mkdir()
    library = await repo.create_library(name="t", path=str(root))
    assert library.id is not None
    meta = await repo.upsert_metadata("AAA-001", title="T", raw=_raw())
    assert meta.id is not None
    video = root / "AAA-001.mp4"
    await repo.create_media_file(library.id, path=str(video), number="AAA-001", metadata_id=meta.id)
    if text is not None and library_exists:
        (root / "AAA-001.nfo").write_bytes(text.encode())
    return meta.id


def _handler(repo: Repository) -> SourcesBackfillHandler:
    return SourcesBackfillHandler(repo, data_dir=None)


def _payload(**kw: Any) -> SourcesBackfillPayload:
    return SourcesBackfillPayload(
        site_keys=["local_nfo"],
        include_archive=False,
        include_resources=False,
        read_nfo_files=True,
        max_per_second=200,
        **kw,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_default_is_off(repo: Repository, store: SourcesStore, tmp_path: Path) -> None:
    await _with_file(repo, tmp_path, NFO)
    result = await _handler(repo).handle(
        SourcesBackfillPayload(site_keys=["local_nfo"], include_archive=False, include_resources=False)
    )
    assert result.result is not None and result.result.nfo_files_read == 0
    assert await _rows(store, "page_fetches") == []


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_same_content_lands_as_seen_with_file_page(
    repo: Repository, store: SourcesStore, tmp_path: Path
) -> None:
    await _with_file(repo, tmp_path, NFO)
    # raw 里的快照与文件解析结果一致 (先按文件解析出规范载荷, 写进 raw)
    from amane.crawlers.sites.local_nfo import parse_nfo

    meta = await repo.get_metadata_by_number("AAA-001")
    assert meta is not None and meta.id is not None
    parsed = parse_nfo(NFO.encode(), "AAA-001")
    assert parsed is not None
    await repo.upsert_metadata("AAA-001", raw={**meta.raw, "local_nfo": parsed.model_dump()})

    result = await _handler(repo).handle(_payload())
    assert result.result is not None
    r = result.result
    assert (r.nfo_files_read, r.nfo_same, r.nfo_changed, r.nfo_missing, r.unreachable_roots) == (1, 1, 0, 0, 0)
    snaps = [x for x in await _rows(store) if x["site_key"] == "local_nfo"]
    assert len(snaps) == 1  # 回填行 (raw) 与读文件的观测内容相同, 不多一行
    pages = await _rows(store, "page_fetches")
    assert [p["origin_kind"] for p in pages] == ["file"]
    assert pages[0]["url"].endswith("AAA-001.nfo") and pages[0]["http_status"] is None
    seen = await _rows(store, "snapshot_seen")
    assert any(s["source"] == "backfill_file" for s in seen)


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_changed_file_adds_a_new_snapshot(
    repo: Repository, store: SourcesStore, tmp_path: Path
) -> None:
    await _with_file(repo, tmp_path, NFO_CHANGED)
    result = await _handler(repo).handle(_payload())
    assert result.result is not None
    assert (result.result.nfo_files_read, result.result.nfo_changed, result.result.nfo_same) == (1, 1, 0)
    snaps = [x for x in await _rows(store) if x["site_key"] == "local_nfo"]
    assert len(snaps) == 2  # raw 里的回填行 + 文件里的新内容
    current = [s for s in snaps if s["superseded_by"] is None]
    assert len(current) == 1 and current[0]["time_basis"] == "observed"


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_counts_missing_files_and_unreachable_roots(
    repo: Repository, store: SourcesStore, tmp_path: Path
) -> None:
    await _with_file(repo, tmp_path, None)  # 库根在, 视频旁没有 NFO
    missing = await _handler(repo).handle(_payload())
    assert missing.result is not None and (missing.result.nfo_missing, missing.result.unreachable_roots) == (1, 0)

    other = tmp_path / "second"
    other.mkdir()
    gone = other / "lib"  # 库根不存在 (NAS 没挂载)
    library = await repo.create_library(name="gone", path=str(gone))
    assert library.id is not None
    meta = await repo.upsert_metadata("BBB-002", title="T", raw={"local_nfo": {"number": "BBB-002", "title": "x"}})
    assert meta.id is not None
    await repo.create_media_file(library.id, path=str(gone / "BBB-002.mp4"), number="BBB-002", metadata_id=meta.id)
    unreachable = await _handler(repo).handle(_payload(metadata_ids=[meta.id]))
    assert unreachable.result is not None
    assert (
        unreachable.result.unreachable_roots,
        unreachable.result.nfo_files_read,
        unreachable.result.nfo_missing,
    ) == (1, 0, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_can_be_cancelled(repo: Repository, store: SourcesStore, tmp_path: Path) -> None:
    await _with_file(repo, tmp_path, NFO)
    payload = SourcesBackfillPayload(
        site_keys=["local_nfo"], include_archive=False, include_resources=False, read_nfo_files=True, max_per_second=1
    )
    task = asyncio.create_task(_handler(repo).handle(payload))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _rows(store, "page_fetches") == []  # 限速等待里被取消, 一份都没读


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_is_mutually_exclusive_with_outputs_check() -> None:
    from amane.scheduler.worker import MUTUALLY_EXCLUSIVE_TYPES

    assert frozenset({TaskType.OUTPUTS_CHECK, TaskType.SOURCES_BACKFILL}) in MUTUALLY_EXCLUSIVE_TYPES


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_skips_a_file_amane_wrote_itself_and_records_an_attempt(
    repo: Repository, store: SourcesStore, tmp_path: Path
) -> None:
    """成果清单里该路径当前就是同哈希的 Amane 写入: 不是外部来源, 不记快照, 只记一条 ``own_output`` 尝试."""
    from amane.library import outputs

    created = outputs.OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = outputs.set_outputs(created)
    try:
        await _with_file(repo, tmp_path, NFO_CHANGED)
        nfo = tmp_path / "lib" / "AAA-001.nfo"
        outputs.record_write(nfo, kind=outputs.OutputKind.NFO, library_root=tmp_path / "lib", existed=False)
        result = await _handler(repo).handle(_payload())
        assert result.result is not None
        assert (result.result.nfo_own_output, result.result.nfo_changed, result.result.nfo_same) == (1, 0, 0)
        assert [s for s in await _rows(store) if s["site_key"] == "local_nfo" and s["time_basis"] == "observed"] == []
        attempts = await _rows(store, "fetch_attempts")
        assert [a["reason"] for a in attempts if a["site_key"] == "local_nfo"] == ["own_output"]
        assert await _rows(store, "page_fetches") == []
    finally:
        outputs.set_outputs(previous)
        created.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_read_nfo_files_resumes_after_the_last_id(repo: Repository, store: SourcesStore, tmp_path: Path) -> None:
    """``after_id`` 从上一轮读到的最后一部之后接着读 (结果里带 ``nfo_last_id``)."""
    first_id = await _with_file(repo, tmp_path, NFO_CHANGED)
    second = await repo.upsert_metadata("BBB-002", title="T", raw={"local_nfo": {"number": "BBB-002", "title": "标题"}})
    assert second.id is not None and second.id > first_id
    library = (await repo.list_libraries())[0]
    assert library.id is not None
    root = tmp_path / "lib"
    await repo.create_media_file(library.id, path=str(root / "BBB-002.mp4"), number="BBB-002", metadata_id=second.id)
    (root / "BBB-002.nfo").write_bytes(b"<movie><num>BBB-002</num><title>BBB-002 \xe6\x96\xb0</title></movie>")

    whole = await _handler(repo).handle(_payload())
    assert whole.result is not None and whole.result.nfo_files_read == 2
    assert whole.result.nfo_last_id == second.id

    rest = await _handler(repo).handle(_payload(nfo_after_id=first_id))
    assert rest.result is not None and rest.result.nfo_files_read == 1
    assert rest.result.nfo_last_id == second.id


@pytest.mark.asyncio(loop_scope="function")
async def test_cancelled_run_hands_back_the_resume_cursor(
    repo: Repository, store: SourcesStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二部处理到一半被取消: ``failure_result`` 交回的结果带着已处理到的游标, 用它续跑只读后面的; 旧的 ``after_id`` 仍可用."""
    first_id = await _with_file(repo, tmp_path, NFO_CHANGED)
    second = await repo.upsert_metadata("BBB-002", title="T", raw={"local_nfo": {"number": "BBB-002", "title": "标题"}})
    assert second.id is not None
    library = (await repo.list_libraries())[0]
    assert library.id is not None
    root = tmp_path / "lib"
    await repo.create_media_file(library.id, path=str(root / "BBB-002.mp4"), number="BBB-002", metadata_id=second.id)
    (root / "BBB-002.nfo").write_bytes(b"<movie><num>BBB-002</num><title>BBB-002 x</title></movie>")

    handler = _handler(repo)
    real = repo.get_media_by_metadata_id

    async def cancel_on_second(metadata_id: int):
        if metadata_id == second.id:
            raise asyncio.CancelledError
        return await real(metadata_id)

    monkeypatch.setattr(repo, "get_media_by_metadata_id", cancel_on_second)
    with pytest.raises(asyncio.CancelledError):
        await handler.handle(_payload())
    partial = handler.failure_result(_payload())
    assert partial is not None and partial.nfo_files_read == 1 and partial.nfo_last_id == second.id

    monkeypatch.setattr(repo, "get_media_by_metadata_id", real)
    resumed = await _handler(repo).handle(_payload(nfo_after_id=first_id))
    assert resumed.result is not None and resumed.result.nfo_files_read == 1
    legacy = await _handler(repo).handle(_payload(after_id=first_id))
    assert legacy.result is not None and legacy.result.nfo_files_read == 1
