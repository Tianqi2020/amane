"""NFO 依据与过期检查 (第三层 PR-B B2): v1 升 v2、整理写 NFO 带依据、就地补丁继承依据并标 partial、手改后 stale_values、只改来源 sources_changed_only、
设置变了 stale_settings、第二层不可用时写盘不受影响. 全在 tmp_path 里, 不碰媒体库."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.service import load_library, recompute
from amane.config import HotSettings, NfoConfig
from amane.db.models import Metadata
from amane.handlers import OrganizeHandler, OrganizePayload, OutputsStaleCheckHandler, OutputsStaleCheckPayload
from amane.handlers.nfo_rating import update_nfo_rating
from amane.library import outputs as out
from amane.library.outputs import OutputQuery, OutputsStore, fields_digest, output_owner, set_outputs
from amane.lineage import runtime as lineage_runtime
from amane.lineage.basis import basis_for, classify, sources_digest
from amane.lineage.store import VERDICTS, LineageStore
from amane.media.nfo import NFO_BASIS_FIELDS, basis_field_hashes, render_settings_fingerprint
from amane.sources.safeopen import DatabaseUnavailable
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

    # 合集的简介写不写收录的番号: 按写 NFO 时的同一份副本比对.
    await repo.upsert_metadata(number="NSFS-039", title=None, tags=[])
    work = AvbaseWork("NSFS-039", "", children=(WorkRef("NSFS-1"), WorkRef("NSFS-2")))
    await recompute(repo, await load_library(repo), [work])
    listing = OutputsStaleCheckHandler(
        repo, lambda: HotSettings().nfo, lambda: HotSettings().name_zh, list_sources=lambda: True
    )
    fourth = await listing.handle(OutputsStaleCheckPayload())
    assert fourth.result is not None and "plot" in fourth.result.by_field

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
        "metadata_id": 7,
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


def _basis(fields: dict[str, str]) -> out.OutputBasis:
    return out.OutputBasis(
        judgment_id=1, values_digest=fields_digest(fields), fields=fields, sources_digest=None, settings="s"
    )


def test_patch_updates_only_fields_whose_recorded_hash_equals_the_before_hash(
    tmp_path: Path, store: OutputsStore
) -> None:
    """M2: 补丁前就已过期的字段 (记的哈希不等于改前哈希), 补丁后仍保留旧哈希, 不会被盖成最新; 与改前一致的才更新."""
    from amane.library import fsops

    root = tmp_path / "lib"
    nfo = root / "X-1.nfo"
    root.mkdir()
    with output_owner(metadata_id=1, number="X-1", basis=_basis({"actors": "old-a", "tags": "old-t", "score": "s0"})):
        fsops.create(nfo, lambda: nfo.write_text("v1"), library_root=root)
    with output_owner(
        metadata_id=1,
        basis_patch={"actors": ("STALE-BEFORE", "new-a"), "tags": ("old-t", "new-t"), "score": (None, "s1")},
    ):
        fsops.create(nfo, lambda: nfo.write_text("v2"), library_root=root)
    row = store.current_row(out.output_key(nfo))
    assert row is not None and row["basis_partial"] == 1
    assert json.loads(row["basis_fields"]) == {"actors": "old-a", "tags": "new-t", "score": "s1"}
    assert row["basis_values_digest"] == fields_digest(json.loads(row["basis_fields"]))


@pytest.mark.asyncio
async def test_rename_patch_keeps_an_already_stale_field_reported_stale(
    repo: Repository, store: OutputsStore, tmp_path: Path
) -> None:
    """M2 端到端: NFO 写出后标签先被手改 (已过期), 再做分类改名补丁; 补丁后过期检查仍报 stale_values (tags)."""
    from amane.db.models import FacetKind
    from amane.db.repo_types import FacetRename
    from amane.handlers.nfo_field_sync import _basis_patch
    from amane.library import fsops

    meta = await repo.upsert_metadata(number="R-1", tags=["甲", "乙"])
    options = NfoConfig()
    basis = out.OutputBasis(
        judgment_id=None,
        values_digest="d",
        fields=basis_field_hashes(meta, options=options),
        sources_digest=None,
        settings=render_settings_fingerprint(options),
    )
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "R-1.nfo"
    with output_owner(metadata_id=meta.id, number="R-1", basis=basis):
        fsops.create(nfo, lambda: nfo.write_text("v1"), library_root=root)
    # 补丁前: 库里的标签已被手改 (另加了「丙」), NFO 没跟上
    meta = await repo.upsert_metadata(number="R-1", tags=["甲", "乙", "丙"])
    # 然后把「乙」改名为「乙2」(库里的值同步变成 甲 乙2 丙)
    meta = await repo.upsert_metadata(number="R-1", tags=["甲", "乙2", "丙"])
    patch = _basis_patch(meta, [FacetRename(kind=FacetKind.TAG, old="乙", new="乙2")], {}, options)
    with output_owner(metadata_id=meta.id, basis_patch=patch):
        fsops.create(nfo, lambda: nfo.write_text("v2"), library_root=root)
    row = store.current_row(out.output_key(nfo))
    assert row is not None
    verdict = await classify(row, meta, options)
    assert verdict.status == "stale_values" and verdict.changed_fields == ["tags"]


@pytest.mark.asyncio
async def test_rename_patch_on_a_current_nfo_stays_current(
    repo: Repository, store: OutputsStore, tmp_path: Path
) -> None:
    from amane.db.models import FacetKind
    from amane.db.repo_types import FacetRename
    from amane.handlers.nfo_field_sync import _basis_patch
    from amane.library import fsops

    meta = await repo.upsert_metadata(number="R-2", tags=["甲", "乙"])
    options = NfoConfig()
    basis = out.OutputBasis(
        judgment_id=None,
        values_digest="d",
        fields=basis_field_hashes(meta, options=options),
        sources_digest=None,
        settings=render_settings_fingerprint(options),
    )
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "R-2.nfo"
    with output_owner(metadata_id=meta.id, number="R-2", basis=basis):
        fsops.create(nfo, lambda: nfo.write_text("v1"), library_root=root)
    meta = await repo.upsert_metadata(number="R-2", tags=["甲", "乙2"])
    patch = _basis_patch(meta, [FacetRename(kind=FacetKind.TAG, old="乙", new="乙2")], {}, options)
    with output_owner(metadata_id=meta.id, basis_patch=patch):
        fsops.create(nfo, lambda: nfo.write_text("v2"), library_root=root)
    row = store.current_row(out.output_key(nfo))
    assert row is not None and (await classify(row, meta, options)).status == "current"


def test_actor_basis_uses_the_same_filtered_list_as_the_nfo() -> None:
    """S6: 默认不写男演员, 依据里的演员取过滤后的名单 (与 write_nfo 一致); 开 male_actors 时取全部."""
    from amane.enums import ActorGender

    meta = Metadata(number="A-1", actors=["女甲", "男乙"])
    genders = {"男乙": ActorGender.MALE}
    base = basis_field_hashes(meta, actor_genders=genders)
    only_women = basis_field_hashes(Metadata(number="A-1", actors=["女甲"]))
    assert base["actors"] == only_women["actors"]
    with_men = basis_field_hashes(meta, actor_genders=genders, options=NfoConfig(male_actors=True))
    assert with_men["actors"] != base["actors"]


@pytest.mark.asyncio
async def test_gender_change_alone_is_not_reported_stale_when_the_written_list_is_unchanged(
    lineage: LineageStore,
) -> None:
    from amane.enums import ActorGender

    options = NfoConfig()
    meta = Metadata(id=3, number="A-2", actors=["女甲", "男乙"])
    genders = {"男乙": ActorGender.MALE}
    fields = basis_field_hashes(meta, actor_genders=genders, options=options)
    row = {
        "metadata_id": 3,
        "basis_values_digest": fields_digest(fields),
        "basis_fields": json.dumps(fields),
        "basis_sources_digest": None,
        "basis_settings": render_settings_fingerprint(options),
    }
    assert (await classify(row, meta, options, genders)).status == "current"
    changed = await classify(row, meta, options, {})  # 性别没了: 男乙会被写进 NFO, 名单变了
    assert changed.status == "stale_values" and changed.changed_fields == ["actors"]


@pytest.mark.asyncio
async def test_row_without_metadata_is_no_basis_not_metadata_gone(lineage: LineageStore) -> None:
    """G4: 成果清单行没有归属影片 (metadata_id 为空) 判 no_basis, 不判 metadata_gone."""
    verdict = await classify({"metadata_id": None, "basis_values_digest": None}, None, NfoConfig())
    assert verdict.status == "no_basis"
    verdict = await classify({"metadata_id": 9, "basis_values_digest": "x"}, None, NfoConfig())
    assert verdict.status == "metadata_gone"


def test_failed_v2_upgrade_does_not_bump_user_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S9: 升级补列失败 (不是重复列) 就抛错, user_version 保持 1, 不会留下「v2 但缺列」的库."""
    path = tmp_path / "_data" / "outputs.db"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript(_V1_SCHEMA)
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    monkeypatch.setitem(out._BASIS_COLUMN_TYPES, "basis_partial", "BOGUS TYPE (")
    broken = OutputsStore(path)
    with pytest.raises((sqlite3.OperationalError, DatabaseUnavailable)):
        broken.list_rows(OutputQuery(), limit=1)
    broken.close()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()


@pytest.mark.asyncio
async def test_discard_mark_patch_updates_only_the_discarded_basis(
    tmp_path: Path, store: OutputsStore, lineage: LineageStore
) -> None:
    """S10: 弃置标记补丁带 basis_patch(discarded), 过期检查不会因此误报; 其它字段哈希不动."""
    from amane.handlers.discard import _nfo_mark
    from amane.media.nfo import write_nfo

    root = tmp_path / "lib"
    root.mkdir()
    video = root / "D-1.mp4"
    video.write_bytes(b"v")
    nfo = root / "D-1.nfo"
    meta = Metadata(id=5, number="D-1", title="T")
    options = HotSettings().nfo
    basis = await basis_for(meta, options)
    assert basis is not None
    with output_owner(metadata_id=5, number="D-1", basis=basis):
        await write_nfo(meta, nfo, options, library_root=root)
    before = _nfo_row(store, nfo)
    with output_owner(metadata_id=5, number="D-1"):
        result = await _nfo_mark(video, None, HotSettings(), discarded=True)
    assert result.outcome.value in {"changed", "CHANGED"} or str(result.outcome).lower().endswith("changed")
    after = _nfo_row(store, nfo)
    assert after["id"] != before["id"] and after["basis_partial"] == 1
    old, new = json.loads(before["basis_fields"]), json.loads(after["basis_fields"])
    assert {k for k in new if new[k] != old[k]} == {"discarded"}
    discarded_meta = meta.model_copy(update={"discarded_at": datetime.now(UTC)})
    assert (await classify(after, discarded_meta, options)).status == "current"


@pytest.mark.parametrize(
    ("kind", "before", "after"),
    [
        ("tag", {"tags": ["甲", "乙", "丙"]}, {"tags": ["甲", "丙"]}),
        ("tag", {"tags": ["甲", "乙", "丙", "丁"]}, {"tags": ["甲", "丙"]}),
        ("studio", {"studio": "乙"}, {"studio": None}),
    ],
    ids=["删一个", "删两个", "片商"],
)
@pytest.mark.asyncio
async def test_delete_patch_on_a_current_nfo_stays_current(
    repo: Repository, store: OutputsStore, tmp_path: Path, kind: str, before: dict, after: dict
) -> None:
    """删分类后 NFO 里已经删掉了, 不该再标「需要重写」."""
    from amane.db.models import FacetKind
    from amane.db.repo_types import FacetRename
    from amane.handlers.nfo_field_sync import _basis_patch
    from amane.library import fsops

    meta = await repo.upsert_metadata(number="R-3", **before)
    options = NfoConfig()
    basis = out.OutputBasis(
        judgment_id=None,
        values_digest="d",
        fields=basis_field_hashes(meta, options=options),
        sources_digest=None,
        settings=render_settings_fingerprint(options),
    )
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "R-3.nfo"
    with output_owner(metadata_id=meta.id, number="R-3", basis=basis):
        fsops.create(nfo, lambda: nfo.write_text("v1"), library_root=root)
    deleted = ["乙", "丁"] if "丁" in str(before) else ["乙"]
    meta.tags = list(after.get("tags") or [])
    meta.studio = after.get("studio")
    patch = _basis_patch(meta, [FacetRename(kind=FacetKind(kind), old=n, new="") for n in deleted], {}, options)
    with output_owner(metadata_id=meta.id, basis_patch=patch):
        fsops.create(nfo, lambda: nfo.write_text("v2"), library_root=root)
    row = store.current_row(out.output_key(nfo))
    assert row is not None and (await classify(row, meta, options)).status == "current"


@pytest.mark.parametrize(("vr", "plain", "kept"), [(True, True, True), (True, False, True), (False, True, False)])
def test_a_protected_vr_tag_left_in_the_nfo_is_not_counted_as_removed(vr: bool, plain: bool, kept: bool) -> None:
    """删标签的补丁不动 VR 的固定写法: NFO 里它还在, 依据不能更新成现在的."""
    from amane.db.models import FacetKind, Metadata
    from amane.db.repo_types import FacetRename
    from amane.handlers.nfo_field_sync import _basis_patch
    from amane.media.nfo import hash_value

    removed = (["VR専用"] if vr else []) + (["乙"] if plain else [])
    meta = Metadata(number="R-1", tags=["甲"])
    renames = [FacetRename(kind=FacetKind.TAG, old=name, new="") for name in removed]

    patch = _basis_patch(meta, renames, {}, NfoConfig())

    written = hash_value(["甲", *removed])  # 删除前写 NFO 时记下的
    before = patch["tags"][0] if "tags" in patch else ()  # 只删 VR 时没有可更新的项: 照过期算
    candidates = before if isinstance(before, tuple) else (before,)
    assert (written in candidates) is not kept
