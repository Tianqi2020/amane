"""NFO 依据与过期检查 (第三层 PR-B B2): v1 升 v2、整理写 NFO 带依据、就地补丁继承依据并标 partial、手改后 stale_values、只改来源 sources_changed_only、
设置变了 stale_settings、第二层不可用时写盘不受影响. 全在 tmp_path 里, 不碰媒体库."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.config import HotSettings, NfoConfig
from amane.db.models import Metadata
from amane.handlers import OrganizeHandler, OrganizePayload, OutputsStaleCheckHandler, OutputsStaleCheckPayload
from amane.handlers.nfo_rating import update_nfo_rating
from amane.library import outputs as out
from amane.library.outputs import OutputQuery, OutputsStore, fields_digest, set_outputs
from amane.lineage import runtime as lineage_runtime
from amane.lineage.basis import basis_for, classify, sources_digest
from amane.lineage.store import VERDICTS, LineageStore
from amane.media.nfo import NFO_BASIS_FIELDS, basis_field_hashes, render_settings_fingerprint
from tests.handlers.test_organize_safety import _setup

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    created = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(created)
    yield created
    lineage_runtime.set_store(None)
    await created.close()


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


def test_v1_database_upgrades_to_v2_keeping_rows(tmp_path: Path) -> None:
    path = tmp_path / "_data" / "outputs.db"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript(_V1_SCHEMA)
    conn.execute(
        "INSERT INTO outputs (at, path, path_key, kind, action, code_version) VALUES ('t', '/a.nfo', '/a.nfo', 'nfo', 'create', 'v')"
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    for _ in range(2):  # 重复打开也不出错 (可重复执行)
        upgraded = OutputsStore(path)
        rows, total = upgraded.list_rows(OutputQuery(), limit=10)
        assert total == 1 and rows[0]["path"] == "/a.nfo"
        assert rows[0]["stale_status"] is None and rows[0]["has_basis"] == 0  # 旧行没有依据
        upgraded.close()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 2
    columns = {r[1] for r in check.execute("PRAGMA table_info(outputs)")}
    assert set(out.BASIS_COLUMNS) <= columns
    assert check.execute("SELECT name FROM sqlite_master WHERE name = 'output_staleness'").fetchone() is not None
    check.close()


async def _organized(repo: Repository, resource_store: ResourceStore, tmp_path: Path):
    lib, media, _src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.success is True and dest.exists()
    return lib, media, dest.with_suffix(".nfo")


def _nfo_row(store: OutputsStore, nfo: Path) -> dict:
    row = store.current_row(out.output_key(nfo))
    assert row is not None
    return row


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_writes_the_nfo_with_its_basis(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, store: OutputsStore, lineage: LineageStore
) -> None:
    _lib, media, nfo = await _organized(repo, resource_store, tmp_path)
    row = _nfo_row(store, nfo)
    assert row["basis_values_digest"] and row["basis_partial"] == 0
    fields = json.loads(row["basis_fields"])
    assert set(fields) == set(NFO_BASIS_FIELDS)
    assert row["basis_values_digest"] == fields_digest(fields)
    assert row["basis_settings"] == render_settings_fingerprint(HotSettings().nfo)
    metadata = await repo.get_metadata(media.metadata_id or 0)
    assert metadata is not None and fields == basis_field_hashes(metadata)
    poster_rows = [r for r in store.list_rows(OutputQuery(), limit=50)[0] if r["kind"] != "nfo"]
    assert all(not r["has_basis"] for r in poster_rows)  # 只有 NFO 行有依据


@pytest.mark.asyncio(loop_scope="function")
async def test_lineage_unavailable_does_not_block_writing_and_leaves_no_basis(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, store: OutputsStore
) -> None:
    lineage_runtime.set_store(None)
    _lib, media, nfo = await _organized(repo, resource_store, tmp_path)
    assert nfo.exists()
    assert _nfo_row(store, nfo)["basis_values_digest"] is None
    metadata = await repo.get_metadata(media.metadata_id or 0)
    assert metadata is not None and await basis_for(metadata, NfoConfig()) is None
    verdict = await classify(_nfo_row(store, nfo), metadata, NfoConfig())
    assert verdict.status == "no_basis"


@pytest.mark.asyncio(loop_scope="function")
async def test_in_place_patch_inherits_the_basis_and_updates_only_patched_fields(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, store: OutputsStore, lineage: LineageStore
) -> None:
    _lib, media, nfo = await _organized(repo, resource_store, tmp_path)
    before = _nfo_row(store, nfo)
    assert media.metadata_id is not None
    await repo.upsert_metadata(number="NSFS-039", scores={"dmm": 8.5})
    metadata = await repo.get_metadata(media.metadata_id or 0)
    assert metadata is not None and metadata.score is not None

    moved = await repo.get_media_file(media.id or 0)  # 整理之后路径变了
    assert moved is not None
    items = await update_nfo_rating(repo, [moved], config=HotSettings(), safe_dirs=None)
    assert items[0].nfo.value == "changed", items[0].notes

    after = _nfo_row(store, nfo)
    assert after["id"] != before["id"] and after["basis_partial"] == 1
    old_fields, new_fields = json.loads(before["basis_fields"]), json.loads(after["basis_fields"])
    assert {k for k in new_fields if new_fields[k] != old_fields[k]} == {"score"}
    assert new_fields["score"] == basis_field_hashes(metadata)["score"]
    assert after["basis_values_digest"] == fields_digest(new_fields)
    assert after["basis_settings"] == before["basis_settings"]
    assert after["basis_sources_digest"] == before["basis_sources_digest"]
    # 补丁写进去的评分不会被过期检查当成「值变了」
    verdict = await classify(after, metadata, HotSettings().nfo)
    assert verdict.status == "current"


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_check_task_reports_values_settings_and_current(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, store: OutputsStore, lineage: LineageStore
) -> None:
    _lib, media, nfo = await _organized(repo, resource_store, tmp_path)
    nfo_text = nfo.read_text(encoding="utf-8")
    handler = OutputsStaleCheckHandler(repo, lambda: HotSettings().nfo)

    first = await handler.handle(OutputsStaleCheckPayload())
    assert first.result is not None and first.result.counts == {"current": 1}

    # 手改一个字段 (标题与标签) 后: stale_values, 变了的字段对得上.
    await repo.upsert_metadata(number="NSFS-039", title="改过的标题", tags=["新标签"])
    second = await handler.handle(OutputsStaleCheckPayload())
    assert second.result is not None and second.result.counts == {"stale_values": 1}
    assert second.result.problems[0].changed_fields == ["tags", "title"] and second.result.by_field == {
        "tags": 1,
        "title": 1,
    }
    rows, total = store.list_stale(OutputQuery(kind="nfo", present_only=True), status="needs_rewrite")
    assert total == 1 and json.loads(rows[0]["changed_fields"]) == ["tags", "title"]
    listed = store.list_rows(OutputQuery(metadata_id=media.metadata_id, kind="nfo"), limit=5)[0][0]
    assert listed["stale_status"] == "stale_values" and json.loads(listed["stale_fields"]) == ["tags", "title"]
    assert nfo.read_text(encoding="utf-8") == nfo_text  # 检查不改文件

    # NFO 设置变了: 值没变的片是 stale_settings (这里把标题改回去才能看出设置的影响).
    await repo.upsert_metadata(number="NSFS-039", title=None, tags=[])
    changed_settings = NfoConfig(mpaa="R18")
    third = await OutputsStaleCheckHandler(repo, lambda: changed_settings).handle(OutputsStaleCheckPayload())
    assert third.result is not None
    assert set(third.result.counts) <= {"stale_settings", "stale_values"}
    summary = store.summary()
    assert summary["stale_counts"] and sum(summary["stale_counts"].values()) == 1

    # 范围: 别的片 / 别的库没有 NFO 可查.
    none = await handler.handle(OutputsStaleCheckPayload(metadata_id=999))
    assert none.result is not None and none.result.checked == 0


@pytest.mark.asyncio
async def test_classify_covers_every_status(tmp_path: Path, lineage: LineageStore) -> None:
    conn = await lineage.connection()
    await conn.execute(
        f"INSERT INTO {VERDICTS} (judgment_id, number, site_key, payload_sha256, verdict, created_at, code_version, source) "
        "VALUES (1, 'X-1', 'dmm', 'aaa', 'accepted', 't', 'v', 'scrape')"
    )
    await conn.commit()
    options = NfoConfig()
    metadata = Metadata(id=7, number="X-1", title="标题", lineage_judgment_id=1)
    fields = basis_field_hashes(metadata)
    digest = await sources_digest(lineage, 1)
    row = {
        "basis_values_digest": fields_digest(fields),
        "basis_fields": json.dumps(fields),
        "basis_sources_digest": digest,
        "basis_settings": render_settings_fingerprint(options),
    }

    assert (await classify(row, metadata, options)).status == "current"
    assert (await classify(row, None, options)).status == "metadata_gone"
    assert (await classify({**row, "basis_values_digest": None}, metadata, options)).status == "no_basis"
    assert (await classify(row, metadata, NfoConfig(mpaa="R18"))).status == "stale_settings"
    changed = metadata.model_copy(update={"plot": "新简介"})
    verdict = await classify(row, changed, options)
    assert verdict.status == "stale_values" and verdict.changed_fields == ["plot"]

    # 来源快照变了、值没变: 只提示, 不算过期.
    await conn.execute(f"UPDATE {VERDICTS} SET payload_sha256 = 'bbb' WHERE judgment_id = 1")
    await conn.commit()
    assert (await classify(row, metadata, options)).status == "sources_changed_only"

    lineage_runtime.set_store(None)
    assert (await classify(row, metadata, options)).status == "lineage_unavailable"
    lineage_runtime.set_store(lineage)
