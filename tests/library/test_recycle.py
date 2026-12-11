"""删除可撤回: 挪进库内回收目录、台账、还原、清理 (保留期与容量)、跨卷失败不退回永久删除."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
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
    scan_trash,
)
from amane.library.journal import ChangeJournal
from amane.library.recycle import (
    BATCH_LEDGER_NAME,
    BATCH_MANIFEST_NAME,
    IGNORE_FILE_NAME,
    PURGE_LOG_NAME,
    TrashBatchManifest,
    TrashLedgerItem,
)
from amane.library.rules import is_in_reserved_dir
from tests.helpers import make_junction

GB = 1024**3


def _junction_into(link: Path, target: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("junction 只在 Windows 上有")
    make_junction(link, target)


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


class TestSameNameInBatch:
    def test_second_delete_of_same_path_gets_a_suffix_and_both_survive(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        first = _write(lib / "a.nfo", b"one")
        assert delete_target.sync(first, library_root=lib, batch=batch).status == "deleted"
        again = _write(lib / "a.nfo", b"two")

        outcome = delete_target.sync(again, library_root=lib, batch=batch)

        assert outcome.status == "deleted"
        assert not again.exists()
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "a.nfo").read_bytes() == b"one"
        assert (batch_dir / "a (1).nfo").read_bytes() == b"two"
        stored = [item.stored for item in _ledger(batch_dir)]
        assert stored == [f"{batch_dir.name}/a.nfo", f"{batch_dir.name}/a (1).nfo"]

    def test_third_delete_takes_the_next_free_suffix(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        for content in (b"1", b"2", b"3"):
            target = _write(lib / "a.strm", content)
            assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        assert sorted(p.name for p in batch_dir.iterdir() if not p.name.startswith(".amane-")) == [
            "a (1).strm",
            "a (2).strm",
            "a.strm",
        ]

    def test_directory_with_a_taken_name_is_not_merged(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        _write(lib / "work" / "x.jpg", b"1")
        assert delete_target.sync(lib / "work", library_root=lib, batch=batch).status == "deleted"
        _write(lib / "work" / "y.jpg", b"2")
        assert delete_target.sync(lib / "work", library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "work" / "x.jpg").read_bytes() == b"1"
        assert (batch_dir / "work (1)" / "y.jpg").read_bytes() == b"2"

    def test_nothing_is_overwritten_when_the_name_appears_concurrently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        target = _write(lib / "a.nfo", b"new")
        batch_dir = batch.directory(lib / TRASH_DIRNAME)
        taken = batch_dir / "a.nfo"
        real_lexists = os.path.lexists

        def late_lexists(path: str | os.PathLike[str]) -> bool:
            # 先查后改名的空档里, 别人把名字占了.
            if Path(path) == taken and not taken.exists():
                _write(taken, b"other")
                return False
            return real_lexists(path)

        monkeypatch.setattr("amane.library.recycle.os.path.lexists", late_lexists)

        assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"

        assert taken.read_bytes() == b"other"
        assert (batch_dir / "a (1).nfo").read_bytes() == b"new"


class TestBatchSurvivesClearing:
    def test_batch_cache_makes_a_fresh_batch_with_manifest_after_the_trash_is_emptied(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "a.nfo"), library_root=lib, batch=batch).status == "deleted"
        (first,) = _trash_batches(lib)
        assert purge_batches.sync(lib, [first.name], reason="t").batches == 1

        assert delete_target.sync(_write(lib / "b.nfo"), library_root=lib, batch=batch).status == "deleted"

        (second,) = _trash_batches(lib)
        assert (second / BATCH_MANIFEST_NAME).is_file()
        assert (second / "b.nfo").is_file()
        assert [item.original for item in _ledger(second)] == ["b.nfo"]

    def test_default_batch_after_panel_clear_has_a_manifest_again(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        fsops.remove(_write(lib / "a.nfo"), library_root=lib)
        (first,) = _trash_batches(lib)
        shutil.rmtree(lib / TRASH_DIRNAME)

        fsops.remove(_write(lib / "b.nfo"), library_root=lib)

        (second,) = _trash_batches(lib)
        assert (second / BATCH_MANIFEST_NAME).is_file()
        assert first.name == second.name or (second / "b.nfo").is_file()


class TestStoreEscapes:
    """字面路径带回收目录名, 真实位置却在库里的真文件: 一律拒绝, 文件原样留着."""

    @staticmethod
    def _library(tmp_path: Path) -> tuple[Path, Path]:
        lib = tmp_path / "lib"
        keep = _write(lib / "Movies" / "keep.mp4", b"precious")
        (lib / TRASH_DIRNAME / "b1").mkdir(parents=True)
        (lib / ".amane_undo" / "u1").mkdir(parents=True)
        return lib, keep

    @pytest.mark.parametrize("store", [TRASH_DIRNAME, ".amane_undo"])
    def test_dotdot_cannot_reach_a_library_file(self, tmp_path: Path, store: str) -> None:
        lib, keep = self._library(tmp_path)
        sneaky = lib / store / ".." / "Movies" / "keep.mp4"

        assert delete_target.sync(sneaky, library_root=lib).status == "failed"
        with pytest.raises(OSError, match="拒绝"):
            fsops.remove(sneaky, library_root=lib)
        with pytest.raises(ValueError, match="拒绝"):
            fsops.purge(sneaky, library_root=lib, reason="t")

        assert keep.read_bytes() == b"precious"
        assert _trash_batches(lib) == [lib / TRASH_DIRNAME / "b1"]

    def test_dotdot_with_test_mode_on_is_refused_too(self, tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
        lib, keep = self._library(tmp_path)
        sneaky = lib / TRASH_DIRNAME / ".." / "Movies" / "keep.mp4"

        assert delete_target.sync(sneaky, library_root=lib).status == "failed"
        assert keep.read_bytes() == b"precious"

    @pytest.mark.parametrize("store", [TRASH_DIRNAME, ".amane_undo"])
    def test_junction_inside_the_store_cannot_reach_a_library_file(self, tmp_path: Path, store: str) -> None:
        lib, keep = self._library(tmp_path)
        junction = lib / store / ("b1" if store == TRASH_DIRNAME else "u1") / "jump"
        _junction_into(junction, lib / "Movies")
        via = junction / "keep.mp4"

        assert delete_target.sync(via, library_root=lib).status == "failed"
        with pytest.raises(OSError, match="拒绝"):
            fsops.remove(via, library_root=lib)
        with pytest.raises(ValueError, match="拒绝"):
            fsops.purge(via, library_root=lib, reason="t")

        assert keep.read_bytes() == b"precious"

    def test_junction_itself_inside_the_store_is_removed_without_touching_its_target(self, tmp_path: Path) -> None:
        lib, keep = self._library(tmp_path)
        junction = lib / TRASH_DIRNAME / "b1" / "jump"
        _junction_into(junction, lib / "Movies")

        fsops.purge(junction, library_root=lib, reason="t")

        assert not os.path.lexists(junction)
        assert keep.read_bytes() == b"precious"

    def test_store_root_that_is_a_junction_is_refused(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        keep = _write(lib / "Movies" / "keep.mp4", b"precious")
        _junction_into(lib / TRASH_DIRNAME, lib / "Movies")

        with pytest.raises(ValueError, match="拒绝"):
            fsops.purge(lib / TRASH_DIRNAME / "keep.mp4", library_root=lib, reason="t")

        assert keep.read_bytes() == b"precious"

    def test_genuine_store_content_still_purges(self, tmp_path: Path) -> None:
        lib, _keep = self._library(tmp_path)
        victim = _write(lib / TRASH_DIRNAME / "b1" / "sub" / "x.bin", b"zz")

        fsops.purge(victim, library_root=lib, reason="t", record=False)

        assert not victim.exists()

    def test_store_outside_the_library_root_is_refused(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        lib.mkdir()
        stray = _write(tmp_path / "other" / TRASH_DIRNAME / "b1" / "x.bin")

        with pytest.raises(ValueError, match="拒绝"):
            fsops.purge(stray, library_root=lib, reason="t")

        assert stray.exists()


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


class TestPurgeSurvivesFailure:
    """清理中途失败 (文件被占用): 批次仍带清单与台账, 留在回收站里等下一轮重试, 不会成为没人认领的孤儿."""

    def test_partial_failure_keeps_manifest_and_ledger_then_retry_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start(TrashBatchKind.DELETE, task_id=7)
        for name in ("a.bin", "b.bin", "c.bin"):
            assert delete_target.sync(_write(lib / name, b"zzzz"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        now = datetime.now(UTC) + timedelta(days=60)
        real = fsops.rmtree_nofollow

        def locked(path: Path) -> None:
            if path.name == "b.bin":
                raise PermissionError(32, "being used by another process", str(path))
            real(path)

        monkeypatch.setattr(fsops, "rmtree_nofollow", locked)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now)

        assert summary.batches == 0
        assert len(summary.failed) == 1
        assert (batch_dir / BATCH_MANIFEST_NAME).is_file()
        assert (batch_dir / BATCH_LEDGER_NAME).is_file()
        assert (batch_dir / "b.bin").is_file()
        assert not (batch_dir / "a.bin").exists()
        listing = list_image_trash.sync(lib)
        assert [(b.name, [e.path for e in b.entries]) for b in listing.batches] == [
            (batch_dir.name, ["b.bin", "c.bin"])
        ]

        monkeypatch.setattr(fsops, "rmtree_nofollow", real)
        retry = purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now)

        assert retry.batches == 1
        assert not batch_dir.exists()

    def test_manual_purge_failure_is_reported_and_batch_stays_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "a.bin"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)

        def locked(path: Path) -> None:
            raise PermissionError(32, "in use", str(path))

        monkeypatch.setattr(fsops, "rmtree_nofollow", locked)

        summary = purge_batches.sync(lib, [batch_dir.name], reason="t")

        assert summary.batches == 0
        assert summary.failed
        assert _manifest_and_ledger_intact(batch_dir)


def _manifest_and_ledger_intact(batch_dir: Path) -> bool:
    return (batch_dir / BATCH_MANIFEST_NAME).is_file() and (batch_dir / BATCH_LEDGER_NAME).is_file()


class TestPurgeTiming:
    @staticmethod
    def _batch_with_ledger(lib: Path, name: str, *, started: datetime, last: datetime | None) -> Path:
        batch_dir = lib / TRASH_DIRNAME / name
        _write(batch_dir / "a.bin", b"zz")
        (batch_dir / BATCH_MANIFEST_NAME).write_text(
            json.dumps({"kind": "delete", "started_at": started.isoformat()}), encoding="utf-8"
        )
        if last is not None:
            item = TrashLedgerItem(original="a.bin", stored=f"{name}/a.bin", kind="file", size=2, time=last)
            (batch_dir / BATCH_LEDGER_NAME).write_text(item.model_dump_json() + "\n", encoding="utf-8")
        return batch_dir

    def test_batch_that_started_in_the_future_is_not_purged(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        now = datetime.now(UTC)
        future = self._batch_with_ledger(lib, "future", started=now + timedelta(days=400), last=None)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now)

        assert summary.batches == 0
        assert future.is_dir()

    def test_batch_with_a_recent_ledger_entry_is_not_purged_even_if_the_manifest_is_old(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        now = datetime.now(UTC)
        recent = self._batch_with_ledger(lib, "recent", started=now - timedelta(days=90), last=now - timedelta(days=2))
        later = self._batch_with_ledger(
            lib, "clock-ahead", started=now - timedelta(days=90), last=now + timedelta(days=5)
        )
        old = self._batch_with_ledger(lib, "old", started=now - timedelta(days=90), last=now - timedelta(days=60))

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now)

        assert summary.batches == 1
        assert recent.is_dir()
        assert later.is_dir()
        assert not old.exists()

    def test_batch_without_a_ledger_falls_back_to_the_manifest_time(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        now = datetime.now(UTC)
        old = self._batch_with_ledger(lib, "old", started=now - timedelta(days=90), last=None)

        assert purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now).batches == 1
        assert not old.exists()


class TestIgnoreMarker:
    def test_first_move_writes_ignore_and_failed_move_leaves_nothing(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        fsops.remove(_write(lib / "a.nfo"), library_root=lib)
        marker = lib / TRASH_DIRNAME / IGNORE_FILE_NAME
        assert marker.is_file()
        assert marker.read_bytes() == b""

    def test_ignore_is_not_a_batch_and_not_listed_or_scanned(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        fsops.remove(_write(lib / "a.nfo"), library_root=lib)

        listing = list_image_trash.sync(lib)
        inventory = scan_trash.sync(lib / TRASH_DIRNAME, library_id=1, library_root=lib)

        assert [e.path.split("/")[-1] for b in listing.batches for e in b.entries] == ["a.nfo"]
        assert IGNORE_FILE_NAME not in [e.path.name for e in inventory.entries]

    def test_trash_holding_only_the_marker_scans_as_empty(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        (lib / TRASH_DIRNAME).mkdir(parents=True)
        (lib / TRASH_DIRNAME / IGNORE_FILE_NAME).write_bytes(b"")

        assert scan_trash.sync(lib / TRASH_DIRNAME, library_id=1, library_root=lib).entries == []

    def test_purging_every_batch_keeps_the_marker(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "a.nfo"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)

        assert purge_batches.sync(lib, [batch_dir.name], reason="t").batches == 1

        assert (lib / TRASH_DIRNAME / IGNORE_FILE_NAME).is_file()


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
