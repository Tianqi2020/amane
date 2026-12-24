"""被覆盖 / 移除前的快照归档, 与字段改前改后记录 (数据三层方案第 0 期)."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.db import raw_archive
from amane.db.models import Actor
from amane.db.raw_archive import archive_raw_changes, archive_snapshot, payload_sha256, record_field_change
from amane.db.repo_types import MetadataFacetChange, WriteMode

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.fixture
def archive_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "archive"
    monkeypatch.setattr(raw_archive, "_archive_dir", directory)
    return directory


def _rows(directory: Path, prefix: str) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(directory.glob(f"{prefix}-*.jsonl")) if directory.exists() else []:
        rows.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    return rows


def _snapshots(directory: Path) -> list[dict]:
    return _rows(directory, "raw-snapshots")


def _changes(directory: Path) -> list[dict]:
    return _rows(directory, "field-changes")


def test_archive_row_shape_and_hash(archive_dir: Path) -> None:
    assert archive_snapshot(
        kind="metadata", subject_id=3, subject="ABC-001", site="dmm", reason="overwritten", payload={"title": "标题"}
    )
    [row] = _snapshots(archive_dir)
    assert row["kind"] == "metadata"
    assert row["subject_id"] == 3
    assert row["subject"] == "ABC-001"
    assert row["site"] == "dmm"
    assert row["reason"] == "overwritten"
    assert row["payload"] == {"title": "标题"}
    assert row["payload_sha256"] == payload_sha256({"title": "标题"})
    assert row["archived_at"]
    # 文件名按月, 追加而不覆盖
    assert list(archive_dir.glob("raw-snapshots-??????.jsonl"))
    archive_snapshot(kind="actor", subject_id=1, subject="a", site="s", reason="x", payload={})
    assert len(_snapshots(archive_dir)) == 2


def test_hash_ignores_key_order() -> None:
    assert payload_sha256({"a": 1, "b": 2}) == payload_sha256({"b": 2, "a": 1})


def test_no_dir_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(raw_archive, "_archive_dir", None)
    assert not archive_snapshot(kind="metadata", subject_id=1, subject="x", site="s", reason="r", payload={})


def test_write_failure_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 归档是覆盖前最后一份旧值: 文件写不进就抛, 调用方中止覆盖."""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(raw_archive, "_archive_dir", blocker / "archive")
    with pytest.raises(raw_archive.ArchiveWriteError, match=raw_archive.ARCHIVE_ERROR_MARKER):
        archive_snapshot(kind="metadata", subject_id=1, subject="x", site="s", reason="r", payload={})


def test_archive_raw_changes_never_raises_on_bad_raw(archive_dir: Path) -> None:
    """raw 不是 dict (或值取不出哈希) 之类的异常只记 error, 不让删除影片 / upsert 失败."""
    assert archive_raw_changes(kind="metadata", subject_id=1, subject="X", old="not-a-dict", new=None) == 0  # type: ignore[arg-type]
    assert archive_raw_changes(kind="metadata", subject_id=1, subject="X", old=["a"], new=None) == 0  # type: ignore[arg-type]
    assert _snapshots(archive_dir) == []


def test_archive_raw_changes_writes_all_sites_in_one_open(archive_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = raw_archive._append_many

    def spy(prefix: str, rows: Any, *, now: Any) -> bool:
        calls.append(len(rows))
        return original(prefix, rows, now=now)

    monkeypatch.setattr(raw_archive, "_append_many", spy)
    old = {"dmm": {"t": 1}, "javdb": {"t": 2}, "mgs:ja": {"t": 3}}
    assert archive_raw_changes(kind="metadata", subject_id=1, subject="X", old=old, new=None) == 3
    assert calls == [3]  # 多站只开一次文件
    assert {r["site"] for r in _snapshots(archive_dir)} == set(old)


class TestMetadataRaw:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_merge_raw_overwrite_archives_old_only_when_different(
        self, repo: Repository, archive_dir: Path
    ) -> None:
        await repo.upsert_metadata(number="ARC-001", raw={"dmm": {"title": "old"}, "javdb": {"title": "same"}})
        await repo.upsert_metadata(
            number="ARC-001", merge_raw=True, raw={"dmm": {"title": "new"}, "javdb": {"title": "same"}}
        )
        [row] = _snapshots(archive_dir)
        assert row["site"] == "dmm"
        assert row["reason"] == "overwritten"
        assert row["payload"] == {"title": "old"}
        assert row["subject"] == "ARC-001"
        assert row["subject_id"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_identical_content_writes_nothing(self, repo: Repository, archive_dir: Path) -> None:
        await repo.upsert_metadata(number="ARC-002", raw={"dmm": {"title": "t"}})
        await repo.upsert_metadata(number="ARC-002", merge_raw=True, raw={"dmm": {"title": "t"}})
        await repo.upsert_metadata(number="ARC-002", raw={"dmm": {"title": "t"}})
        assert _snapshots(archive_dir) == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_whole_replace_archives_sites_that_vanish_or_change(
        self, repo: Repository, archive_dir: Path
    ) -> None:
        await repo.upsert_metadata(
            number="ARC-003", raw={"dmm": {"title": "a"}, "javdb": {"title": "b"}, "fanza": {"title": "c"}}
        )
        await repo.upsert_metadata(number="ARC-003", raw={"dmm": {"title": "a2"}, "fanza": {"title": "c"}})
        by_site = {row["site"]: row for row in _snapshots(archive_dir)}
        assert set(by_site) == {"dmm", "javdb"}
        assert by_site["javdb"]["reason"] == "replaced_whole"
        assert by_site["dmm"]["reason"] == "overwritten"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_drop_raw_sites_archives_wrong_site(self, repo: Repository, archive_dir: Path) -> None:
        await repo.upsert_metadata(
            number="ARC-004", raw={"dmm": {"title": "ok"}, "javdb": {"title": "wrong"}, "javdb:ja": {"title": "w2"}}
        )
        await repo.upsert_metadata(number="ARC-004", merge_raw=True, drop_raw_sites=["javdb"], raw={})
        rows = _snapshots(archive_dir)
        assert {r["site"] for r in rows} == {"javdb", "javdb:ja"}
        assert all(r["reason"] == "dropped_mismatch" for r in rows)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_merge_entries_archives_discarded_snapshot(self, repo: Repository, archive_dir: Path) -> None:
        target = await repo.upsert_metadata(number="ARC-010", raw={"javdb": {"title": "target"}})
        source = await repo.upsert_metadata(
            number="ARC-0010", raw={"javdb": {"title": "source"}, "dmm": {"title": "kept"}}
        )
        assert target.id is not None and source.id is not None
        await repo.merge_metadata_entries(target.id, [source.id])
        [row] = _snapshots(archive_dir)
        assert row["reason"] == "merge_discarded"
        assert row["site"] == "javdb"
        assert row["payload"] == {"title": "source"}
        assert row["subject_id"] == target.id
        assert row["extra"]["source_id"] == source.id

    @pytest.mark.asyncio(loop_scope="function")
    async def test_manual_raw_replacement_archived(self, repo: Repository, archive_dir: Path) -> None:
        meta = await repo.upsert_metadata(number="ARC-005", raw={"dmm": {"title": "a"}})
        assert meta.id is not None
        await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, raw={})
        [row] = _snapshots(archive_dir)
        assert row["site"] == "dmm"


class TestActorRaw:
    @staticmethod
    async def _actor(repo: Repository, name: str) -> Actor:
        await repo.upsert_metadata(number=f"AA-{name}", actors=[name])
        actor = (await repo.get_actors_by_names([name]))[0]
        assert actor.id is not None
        return actor

    @pytest.mark.asyncio(loop_scope="function")
    async def test_site_overwrite_archived(self, repo: Repository, archive_dir: Path) -> None:
        actor = await self._actor(repo, "Over")
        actor.raw = {"minnano": {"birthday": "1990-01-01"}}
        await repo.save_actor(actor)
        assert _snapshots(archive_dir) == []  # 首次写入没有旧内容
        actor.raw = {"minnano": {"birthday": "1991-01-01"}}
        await repo.save_actor(actor)
        [row] = _snapshots(archive_dir)
        assert row["kind"] == "actor"
        assert row["subject"] == "Over"
        assert row["reason"] == "overwritten"
        assert row["payload"] == {"birthday": "1990-01-01"}
        actor.raw = {"minnano": {"birthday": "1991-01-01"}}
        await repo.save_actor(actor)
        assert len(_snapshots(archive_dir)) == 1  # 相同内容不再写

    @pytest.mark.asyncio(loop_scope="function")
    async def test_clear_person_archives_every_site(self, repo: Repository, archive_dir: Path) -> None:
        actor = await self._actor(repo, "Clr")
        actor.raw = {"minnano": {"a": 1}, "theporndb": {"b": 2}}
        await repo.save_actor(actor)
        assert actor.id is not None
        await repo.clear_actor_person(actor.id)
        rows = _snapshots(archive_dir)
        assert {r["site"] for r in rows} == {"minnano", "theporndb"}
        assert all(r["reason"] == "actor_cleared" for r in rows)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_clear_archives(self, repo: Repository, archive_dir: Path) -> None:
        actor = await self._actor(repo, "BClr")
        actor.raw = {"minnano": {"a": 1}}
        await repo.save_actor(actor)
        assert actor.id is not None
        await repo.batch_clear_actor_person([actor.id])
        assert [r["reason"] for r in _snapshots(archive_dir)] == ["actor_cleared"]


class TestFieldChanges:
    def test_unchanged_value_not_written(self, archive_dir: Path) -> None:
        assert not record_field_change(
            kind="metadata", subject_id=1, subject="X-1", field="tags", before=["a"], after=["a"], source="manual"
        )
        assert _changes(archive_dir) == []

    def test_changed_value_written(self, archive_dir: Path) -> None:
        assert record_field_change(
            kind="metadata",
            subject_id=1,
            subject="X-1",
            field="tags",
            before=["a"],
            after=["b"],
            source="nfo_tag_repair",
            task_id=7,
        )
        [row] = _changes(archive_dir)
        assert row["field"] == "tags"
        assert row["before"] == ["a"]
        assert row["after"] == ["b"]
        assert row["source"] == "nfo_tag_repair"
        assert row["task_id"] == 7
        assert row["subject"] == "X-1"
        assert row["changed_at"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_manual_update_records_each_changed_field(self, repo: Repository, archive_dir: Path) -> None:
        meta = await repo.upsert_metadata(number="FC-001", title="old", plot="same")
        assert meta.id is not None
        await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="new", plot="same")
        rows = _changes(archive_dir)
        assert [(r["field"], r["before"], r["after"], r["source"]) for r in rows] == [("title", "old", "new", "manual")]
        assert rows[0]["subject"] == "FC-001"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_auto_update_does_not_record_here(self, repo: Repository, archive_dir: Path) -> None:
        meta = await repo.upsert_metadata(number="FC-002", title="old")
        assert meta.id is not None
        await repo.update_metadata(meta.id, title="new")
        assert _changes(archive_dir) == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_set_film_tags_records_tag_change(self, repo: Repository, archive_dir: Path) -> None:
        meta = await repo.upsert_metadata(number="FC-003", tags=["Old"])
        assert meta.id is not None
        applied = await repo.set_film_tags(
            [MetadataFacetChange(metadata_id=meta.id, before=["New"], after=["Old"])], source="tag_translation_repair"
        )
        assert len(applied) == 1
        [row] = _changes(archive_dir)
        assert row["field"] == "tags"
        assert row["before"] == ["Old"]
        assert row["after"] == ["New"]
        assert row["source"] == "tag_translation_repair"
        assert row["subject"] == "FC-003"
        # 真值已不等于 after 的影片不动, 也不记
        await repo.set_film_tags([MetadataFacetChange(metadata_id=meta.id, before=["Z"], after=["Old"])], source="x")
        assert len(_changes(archive_dir)) == 1


class TestArchiveNeverBlocksWrites:
    """归档是旁路: 任何异常 (不止 OSError) 都只记日志, 不能让刮削写入失败."""

    def test_lone_surrogate_snapshot_is_written_escaped(self, archive_dir: Path) -> None:
        payload = {"title": "标题\ud83d", "plot": "ok"}  # 截断的表情留下孤立代理字符
        assert archive_snapshot(kind="metadata", subject_id=1, subject="X-1", site="dmm", reason="r", payload=payload)
        [row] = _snapshots(archive_dir)
        assert row["payload"]["plot"] == "ok"
        assert row["payload"]["title"].startswith("标题")
        assert row["payload_sha256"] == payload_sha256(payload)  # 哈希与落盘同一口径

    def test_non_oserror_in_snapshot_is_swallowed(self, archive_dir: Path) -> None:
        payload = {1: "a", "b": 2}  # sort_keys 比较 int 与 str: TypeError
        assert not archive_snapshot(kind="metadata", subject_id=1, subject="X-1", site="s", reason="r", payload=payload)
        assert _snapshots(archive_dir) == []

    def test_non_oserror_in_field_change_is_swallowed(self, archive_dir: Path) -> None:
        assert not record_field_change(
            kind="metadata", subject_id=1, subject="X", field="f", before={1: "a", "b": 2}, after="z", source="manual"
        )

    def test_lone_surrogate_field_change_written(self, archive_dir: Path) -> None:
        assert record_field_change(
            kind="metadata", subject_id=1, subject="X", field="title", before="a\ud83d", after="b", source="manual"
        )
        [row] = _changes(archive_dir)
        assert row["after"] == "b"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rescrape_with_surrogate_snapshot_still_succeeds(self, repo: Repository, archive_dir: Path) -> None:
        await repo.upsert_metadata(number="SUR-001", raw={"dmm": {"title": "旧\ud83d"}})
        meta = await repo.upsert_metadata(number="SUR-001", merge_raw=True, raw={"dmm": {"title": "新"}})
        assert meta.raw["dmm"]["title"] == "新"
        [row] = _snapshots(archive_dir)
        assert row["reason"] == "overwritten"


class TestFilmDeleteArchive:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_delete_metadata_archives_raw_first(self, repo: Repository, archive_dir: Path) -> None:
        meta = await repo.upsert_metadata(number="DEL-001", raw={"dmm": {"title": "a"}, "javdb": {"title": "b"}})
        assert meta.id is not None
        assert await repo.delete_metadata(meta.id)
        rows = _snapshots(archive_dir)
        assert {r["site"] for r in rows} == {"dmm", "javdb"}
        assert {r["reason"] for r in rows} == {"film_deleted"}
        assert {r["subject"] for r in rows} == {"DEL-001"}
        assert {r["subject_id"] for r in rows} == {meta.id}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_delete_archives_each_film(self, repo: Repository, archive_dir: Path) -> None:
        a = await repo.upsert_metadata(number="DEL-002", raw={"dmm": {"title": "a"}})
        b = await repo.upsert_metadata(number="DEL-003", raw={"dmm": {"title": "b"}})
        assert a.id is not None and b.id is not None
        assert await repo.batch_delete_metadata([a.id, b.id, 99999]) == (2, 1)
        assert {(r["subject"], r["reason"]) for r in _snapshots(archive_dir)} == {
            ("DEL-002", "film_deleted"),
            ("DEL-003", "film_deleted"),
        }


class TestMoveLibraryTagRecords:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_move_library_tag_records_before_after_with_source(self, repo: Repository, archive_dir: Path) -> None:
        first = await repo.upsert_metadata(number="MV-001", tags=["OldTag", "Keep"])
        second = await repo.upsert_metadata(number="MV-002", tags=["OldTag"])
        change = await repo.move_library_tag("OldTag", "NewTag", keep_rules=False, source="tag_translation_repair")
        assert change is not None
        rows = {r["subject"]: r for r in _changes(archive_dir)}
        assert set(rows) == {"MV-001", "MV-002"}
        assert rows["MV-002"]["field"] == "tags"
        assert "OldTag" in rows["MV-002"]["before"] and "NewTag" in rows["MV-002"]["after"]
        assert "OldTag" not in rows["MV-002"]["after"]
        assert {r["source"] for r in rows.values()} == {"tag_translation_repair"}
        assert first.id in {r["subject_id"] for r in rows.values()} and second.id is not None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_many_films_batched_without_error(self, repo: Repository, archive_dir: Path) -> None:
        for i in range(3):
            await repo.upsert_metadata(number=f"BAT-{i}", tags=["BulkOld"])
        assert await repo.move_library_tag("BulkOld", "BulkNew", source="manual") is not None
        assert len(_changes(archive_dir)) == 3

    def test_batch_writer_opens_file_once(self, archive_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        real_open = Path.open

        def counting_open(self: Path, *args: Any, **kwargs: Any):
            if self.suffix == ".jsonl":
                opened.append(self.name)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", counting_open)
        items = [(i, f"N-{i}", ["a"], ["b"]) for i in range(50)]
        assert raw_archive.record_field_changes(kind="metadata", field="tags", source="x", items=items) == 50
        assert len(opened) == 1
        assert len(_changes(archive_dir)) == 50


def test_stale_mark_constant_matches_aggregate() -> None:
    from amane.aggregate.stale import IDENTITY_MARK, STALE_MARK
    from amane.db import raw_archive

    assert raw_archive._STALE_MARK == STALE_MARK
    assert raw_archive._IDENTITY_MARK == IDENTITY_MARK


@pytest.mark.asyncio(loop_scope="function")
async def test_only_stale_mark_change_is_not_archived(repo: Repository, archive_dir: Path) -> None:
    """沿用旧快照只加 / 刷新 ``_stale`` 标记: 内容还在 raw 里, 不归档 (否则每次全量重刮都会把所有没取到的站再写一遍)."""
    await repo.upsert_metadata(number="ARC-STALE", raw={"dmm": {"title": "t"}, "javdb": {"title": "j"}})
    await repo.upsert_metadata(number="ARC-STALE", merge_raw=True, raw={"javdb": {"title": "j2"}})
    rows = _snapshots(archive_dir)
    assert {r["site"] for r in rows} == {"javdb"}


def test_only_identity_mark_change_is_not_archived(archive_dir: Path) -> None:
    """身份核对只给快照加 / 改 ``_identity`` 标记: 内容没变, 不归档; 内容变了照常归档."""
    old = {"dmm": {"title": "t"}, "javdb": {"title": "j"}}
    new = {
        "dmm": {"title": "t", "_identity": {"state": "excluded"}},
        "javdb": {"title": "j2", "_identity": {"state": "held"}},
    }
    raw_archive.archive_raw_changes(kind="metadata", subject_id=1, subject="ARC-ID", old=old, new=new)
    assert {r["site"] for r in _snapshots(archive_dir)} == {"javdb"}


def test_payload_sha256_ignores_any_underscore_key() -> None:
    """哈希与 ``_same_content`` 同口径: 顶层任意 ``_`` 开头的键都不参与, 嵌套的不去."""
    base = {"title": "t", "nested": {"_x": 1}}
    assert payload_sha256({**base, "_stale": {"at": 1}}) == payload_sha256(base)
    assert payload_sha256({**base, "_whatever": 1, "_rescue": True}) == payload_sha256(base)
    assert payload_sha256({"title": "t", "nested": {}}) != payload_sha256(base)
    assert payload_sha256([1, 2]) == payload_sha256([1, 2])


def test_same_content_ignores_any_underscore_key() -> None:
    assert raw_archive._same_content({"a": 1, "_foo": 1}, {"a": 1, "_bar": 2})
    assert raw_archive._same_content({"a": 1, "_foo": 1}, {"a": 1})
    assert not raw_archive._same_content({"a": 1, "_foo": 1}, {"a": 2, "_foo": 1})


def test_lineage_payload_sha256_matches_raw_archive() -> None:
    from amane.lineage.store import payload_sha256 as lineage_sha

    snap = {"title": "t", "_stale": {"at": "x"}, "_identity": {"state": "held"}}
    assert lineage_sha(snap) == payload_sha256({"title": "t"})


def test_same_content_compares_source_url_in_normalized_form(archive_dir: Path) -> None:
    """建议 1(c) / 清理建议 4: 规范化上线前存的快照 source_url 带跟踪参数, 上线后第一次重刮只差这些参数的不算 overwritten;
    正文与哈希不改, 只在比较时用规范化后的值."""
    old = {"title": "t", "source_url": "https://dmm.test/d/?id=abc&i3_ref=search&i3_ord=3"}
    new = {"title": "t", "source_url": "https://dmm.test/d/?id=abc"}
    assert raw_archive._same_content(new, old)
    assert not raw_archive._same_content({**new, "title": "t2"}, old)
    assert not raw_archive._same_content({**new, "source_url": "https://dmm.test/d/?id=xyz"}, old)
    assert payload_sha256(old) != payload_sha256(new)  # 哈希口径没动
    assert old["source_url"].endswith("i3_ord=3")  # 正文没动
    raw_archive.archive_raw_changes(
        kind="metadata",
        subject_id=1,
        subject="ARC-URL",
        old={"dmm": old, "javdb": {"title": "j"}},
        new={"dmm": new, "javdb": {"title": "j2"}},
    )
    assert {r["site"] for r in _snapshots(archive_dir)} == {"javdb"}  # dmm 只差跟踪参数: 不归档


def test_batch_backup_reports_failure_instead_of_raising(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 删除前的整批备份写不进: 返回假, 调用方据此不删并报中文原因 (不是 500)."""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(raw_archive, "_archive_dir", blocker / "archive")
    assert not raw_archive.archive_rows([{"kind": "discard_delete:metadata", "row": {}}])
