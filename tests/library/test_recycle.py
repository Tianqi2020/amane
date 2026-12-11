"""删除可撤回: 挪进库内回收目录、台账、还原、清理 (保留期与容量)、跨卷失败不退回永久删除."""

from __future__ import annotations

import errno
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amane.handlers._common import scan_library
from amane.library import (
    TRASH_DIRNAME,
    DeleteTally,
    LibraryFileKind,
    LibraryScan,
    RecycleBatch,
    RestoreItem,
    RestoreOutcome,
    TrashBatch,
    TrashBatchKind,
    delete_target,
    fsops,
    list_image_trash,
    purge_batches,
    purge_expired,
    restore_from_trash,
    scan_inventory,
)
from amane.library.journal import ChangeJournal
from amane.library.recycle import (
    BATCH_LEDGER_NAME,
    BATCH_MANIFEST_NAME,
    PURGE_LOG_NAME,
    TrashBatchManifest,
    TrashLedgerItem,
)
from amane.library.rules import is_in_reserved_dir

GB = 1024**3


def _write(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _trash_batches(root: Path) -> list[Path]:
    trash = root / TRASH_DIRNAME
    if not trash.is_dir():
        return []
    return sorted(child for child in trash.iterdir() if child.is_dir())


def _ledger(batch_dir: Path) -> list[TrashLedgerItem]:
    lines = (batch_dir / BATCH_LEDGER_NAME).read_text(encoding="utf-8").splitlines()
    return [TrashLedgerItem.model_validate_json(line) for line in lines]


def _old_batch(root: Path, name: str, *, age_days: float, size: int, kind: str = "delete") -> Path:
    """造一个给定年龄与大小的批次 (清单里的开始时间按 age_days 倒推)."""
    batch_dir = root / TRASH_DIRNAME / name
    _write(batch_dir / "a.bin", b"z" * size)
    started = datetime.now(UTC) - timedelta(days=age_days)
    (batch_dir / BATCH_MANIFEST_NAME).write_text(
        json.dumps({"kind": kind, "started_at": started.isoformat()}), encoding="utf-8"
    )
    return batch_dir


class TestDeleteMovesIntoTrash:
    def test_file_is_renamed_into_batch_with_manifest_and_ledger(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        target = _write(lib / "Studio" / "ABC-1" / "ABC-1.mkv", b"0123456789")
        batch = RecycleBatch.start(TrashBatchKind.DELETE, task_id=42)

        outcome = delete_target.sync(target, library_root=lib, batch=batch)

        assert outcome.status == "deleted"
        assert not target.exists()
        assert outcome.files == []
        assert outcome.trashed_bytes == 10
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "Studio" / "ABC-1" / "ABC-1.mkv").read_bytes() == b"0123456789"
        manifest = TrashBatchManifest.model_validate_json((batch_dir / BATCH_MANIFEST_NAME).read_bytes())
        assert (manifest.kind, manifest.task_id) == (TrashBatchKind.DELETE, 42)
        (item,) = _ledger(batch_dir)
        assert item.original == "Studio/ABC-1/ABC-1.mkv"
        assert item.stored == f"{batch_dir.name}/Studio/ABC-1/ABC-1.mkv"
        assert (item.kind, item.size, item.task_id) == ("file", 10, 42)

    def test_directory_moves_as_one_rename_and_sizes_add_up(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _write(lib / "work" / "a.jpg", b"aaaa")
        _write(lib / "work" / "sub" / "b.jpg", b"bb")
        tally = DeleteTally()

        tally.record(delete_target.sync(lib / "work", library_root=lib))

        assert not (lib / "work").exists()
        assert (tally.deleted, tally.failed, tally.freed_bytes, tally.trashed_bytes) == (1, 0, 0, 6)
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "work" / "sub" / "b.jpg").read_bytes() == b"bb"
        (item,) = _ledger(batch_dir)
        assert (item.kind, item.size) == ("dir", 6)

    def test_fsops_remove_is_recoverable_without_test_mode(self, tmp_path: Path) -> None:
        """零散删除 (整理替换 NFO 等) 同样挪进回收目录; 同一时段共用一个批次."""
        lib = tmp_path / "lib"
        first = _write(lib / "a" / "x.nfo", b"1")
        second = _write(lib / "b" / "y.nfo", b"22")

        fsops.remove(first, library_root=lib)
        fsops.remove(second, library_root=lib)

        assert not first.exists()
        assert not second.exists()
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "a" / "x.nfo").read_bytes() == b"1"
        assert [item.original for item in _ledger(batch_dir)] == ["a/x.nfo", "b/y.nfo"]

    def test_missing_ok_and_missing_error(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        lib.mkdir()
        fsops.remove(lib / "gone", library_root=lib, missing_ok=True)
        with pytest.raises(FileNotFoundError):
            fsops.remove(lib / "gone", library_root=lib)
        assert _trash_batches(lib) == []

    def test_without_library_root_only_unlinks_a_file(self, tmp_path: Path) -> None:
        """没有库根的目标 (链接树里的指针文件) 没有回收目录可挪, 直接删; 整目录删除必须有库根."""
        pointer = _write(tmp_path / "links" / "a.strm", b"path")
        fsops.remove(pointer)
        assert not pointer.exists()
        with pytest.raises(ValueError, match="库根"):
            fsops.remove_tree(tmp_path, library_root=None)  # type: ignore[arg-type]

    def test_test_mode_keeps_using_the_undo_store(self, tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
        """测试模式开着时仍按记账方式挪进 .amane_undo, 不产生回收批次."""
        lib = tmp_path / "lib"
        target = _write(lib / "a.mkv", b"abc")

        outcome = delete_target.sync(target, library_root=lib)

        assert outcome.status == "deleted"
        assert outcome.trashed_bytes == 0
        assert not target.exists()
        assert _trash_batches(lib) == []
        assert (lib / ".amane_undo").is_dir()


class TestCrossVolumeFailure:
    @pytest.mark.parametrize("is_dir", [False, True])
    def test_rename_failure_is_failed_and_never_falls_back_to_permanent_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_dir: bool
    ) -> None:
        lib = tmp_path / "lib"
        if is_dir:
            target = lib / "work"
            _write(target / "a.mkv", b"data")
            probe = target / "a.mkv"
        else:
            target = _write(lib / "a.mkv", b"data")
            probe = target

        def refuse(self: Path, dest: Path) -> Path:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self))

        monkeypatch.setattr(Path, "rename", refuse)

        outcome = delete_target.sync(target, library_root=lib)

        assert outcome.status == "failed"
        assert outcome.error is not None
        assert probe.read_bytes() == b"data"
        # 失败时不留空的批次目录.
        assert _trash_batches(lib) == []

    def test_existing_name_in_batch_is_failed_not_overwritten(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        first = _write(lib / "a.mkv", b"one")
        assert delete_target.sync(first, library_root=lib, batch=batch).status == "deleted"
        again = _write(lib / "a.mkv", b"two")

        outcome = delete_target.sync(again, library_root=lib, batch=batch)

        assert outcome.status == "failed"
        assert again.read_bytes() == b"two"
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "a.mkv").read_bytes() == b"one"


class TestRestore:
    def test_restore_file_deleted_inside_a_directory(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _write(lib / "work" / "sub" / "a.jpg", b"aaaa")
        assert delete_target.sync(lib / "work", library_root=lib).status == "deleted"

        listing = list_image_trash.sync(lib)

        (group,) = listing.batches
        assert group.manifest.kind is TrashBatchKind.DELETE
        assert [entry.path for entry in group.entries] == ["work/sub/a.jpg"]
        assert BATCH_LEDGER_NAME not in [entry.path for entry in group.entries]
        results = restore_from_trash.sync(
            lib, [RestoreItem(batch=group.name, path="work/sub/a.jpg")], TrashBatch.start(TrashBatchKind.RESTORE)
        )

        assert [r.outcome for r in results] == [RestoreOutcome.RESTORED]
        assert (lib / "work" / "sub" / "a.jpg").read_bytes() == b"aaaa"
        # 还原后批次里只剩元数据文件, 批次目录一并清掉.
        assert all(batch.name != group.name for batch in _trash_batches(lib))

    def test_metadata_files_cannot_be_restored(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        target = _write(lib / "a.mkv", b"x")
        delete_target.sync(target, library_root=lib)
        (batch_dir,) = _trash_batches(lib)

        results = restore_from_trash.sync(
            lib,
            [RestoreItem(batch=batch_dir.name, path=BATCH_LEDGER_NAME)],
            TrashBatch.start(TrashBatchKind.RESTORE),
        )

        assert [r.outcome for r in results] == [RestoreOutcome.FAILED]
        assert (batch_dir / BATCH_LEDGER_NAME).exists()


class TestPurge:
    def test_purge_refuses_paths_outside_the_store(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        target = _write(lib / "a.mkv")
        with pytest.raises(ValueError, match="回收目录"):
            fsops.purge(target, library_root=lib, reason="x")
        assert target.exists()

    def test_purge_deletes_and_records(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch_dir = _old_batch(lib, "20260101-000000", age_days=1, size=7)

        fsops.purge(batch_dir, library_root=lib, reason="手动清理")

        assert not batch_dir.exists()
        record = json.loads((lib / TRASH_DIRNAME / PURGE_LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
        assert record["path"] == "20260101-000000"
        assert record["reason"] == "手动清理"
        assert record["size"] >= 7

    def test_panel_clear_of_trash_content_is_permanent_and_leaves_no_residue(self, tmp_path: Path) -> None:
        """回收站面板清空走 delete_target: 回收目录里的内容永久删除 (不再挪进回收目录), 清空后不留记录文件 (只记日志)."""
        lib = tmp_path / "lib"
        old = _write(lib / TRASH_DIRNAME / "legacy" / "old.mkv", b"old!")

        outcome = delete_target.sync(old, library_root=lib)

        assert outcome.status == "deleted"
        assert outcome.trashed_bytes == 0
        assert [f.size for f in outcome.files] == [4]
        assert not old.exists()
        assert not (lib / TRASH_DIRNAME / "legacy" / "old.mkv").exists()
        assert not (lib / TRASH_DIRNAME / PURGE_LOG_NAME).exists()
        assert list((lib / TRASH_DIRNAME).rglob("*.mkv")) == []

    @pytest.mark.parametrize(
        ("retention_days", "max_bytes", "expected_left"),
        [
            (30, 0, ["recent", "mid"]),
            (5, 0, ["recent"]),
            (0, 0, ["recent", "mid", "ancient"]),
            (0, 250, ["recent"]),
            (30, 250, ["recent"]),
            (0, 10_000, ["recent", "mid", "ancient"]),
        ],
    )
    def test_purge_expired_by_age_and_capacity(
        self, tmp_path: Path, retention_days: int, max_bytes: int, expected_left: list[str]
    ) -> None:
        lib = tmp_path / "lib"
        _old_batch(lib, "ancient", age_days=90, size=100)
        _old_batch(lib, "mid", age_days=10, size=100)
        _old_batch(lib, "recent", age_days=1, size=100)

        summary = purge_expired.sync(lib, retention_days=retention_days, max_bytes=max_bytes)

        left = sorted(b.name for b in _trash_batches(lib))
        assert left == sorted(expected_left)
        assert summary.batches == 3 - len(expected_left)
        assert summary.failed == []

    def test_purge_expired_only_touches_delete_batches_with_manifest(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _old_batch(lib, "images", age_days=400, size=10, kind="organize")
        legacy = _write(lib / TRASH_DIRNAME / "legacy-no-manifest" / "x.mkv", b"x")
        _old_batch(lib, "deleted", age_days=400, size=10)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0)

        assert sorted(b.name for b in _trash_batches(lib)) == ["images", "legacy-no-manifest"]
        assert legacy.exists()
        assert summary.batches == 1

    def test_purge_expired_is_idle_while_test_mode_is_on(
        self, tmp_path: Path, test_mode_journal: ChangeJournal
    ) -> None:
        lib = tmp_path / "lib"
        _old_batch(lib, "ancient", age_days=90, size=10)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0)

        assert summary.batches == 0
        assert [b.name for b in _trash_batches(lib)] == ["ancient"]

    @pytest.mark.parametrize("name", ["", "..", "a/b", "a\\b", "no-such", "legacy"])
    def test_purge_batches_rejects_bad_names(self, tmp_path: Path, name: str) -> None:
        lib = tmp_path / "lib"
        _write(lib / TRASH_DIRNAME / "legacy" / "x.mkv", b"x")
        _write(lib / "outside.mkv", b"o")

        summary = purge_batches.sync(lib, [name], reason="手动清理")

        assert summary.batches == 0
        assert len(summary.failed) == 1
        assert (lib / TRASH_DIRNAME / "legacy" / "x.mkv").exists()
        assert (lib / "outside.mkv").exists()

    def test_purge_batches_removes_listed_batch_only(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        _old_batch(lib, "keep", age_days=1, size=3)
        _old_batch(lib, "drop", age_days=1, size=3)

        summary = purge_batches.sync(lib, ["drop"], reason="手动清理")

        assert (summary.batches, summary.failed) == (1, [])
        assert [b.name for b in _trash_batches(lib)] == ["keep"]


class TestTrashIsNotLibraryContent:
    """被删进回收目录的影片 (整片、带目录) 不是库内容: 入库扫描、清理清单、查重候选都不看它."""

    def test_scan_and_inventory_skip_trashed_film(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        film = _write(lib / "Studio" / "ABC-1" / "ABC-1.mkv", b"v" * 100)
        _write(lib / "keep" / "KEEP-1.mkv", b"k" * 100)
        assert delete_target.sync(film.parent, library_root=lib).status == "deleted"
        assert any((lib / TRASH_DIRNAME).rglob("ABC-1.mkv"))

        hits = scan_library.sync(lib, recursive=True, scan=LibraryScan())
        inventory = scan_inventory.sync(
            lib,
            library_id=1,
            library_root=lib,
            recursive=True,
            patterns=[],
            scan=LibraryScan(blacklist_patterns=["ABC"], min_file_size=1000),
        )

        assert {hit.path.name for hit in hits if hit.kind is LibraryFileKind.MEDIA} == {"KEEP-1.mkv"}
        assert all(TRASH_DIRNAME not in entry.path.parts for entry in inventory.entries)
        assert is_in_reserved_dir(next((lib / TRASH_DIRNAME).rglob("ABC-1.mkv")))
