"""删除可撤回: 挪进库内回收目录、台账、还原、清理 (保留期与容量)、跨卷失败不退回永久删除."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import stat
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
    PURGING_PREFIX,
    TrashBatchManifest,
    TrashLedgerItem,
    is_reparse,
    remove_batch,
    store_refusal,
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


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("limits", [(30, 0), (0, 1)], ids=["by_age", "by_capacity"])
async def test_cancelling_the_purge_stops_after_the_batch_in_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: tuple[int, int]
) -> None:
    lib = tmp_path / "lib"
    for name, age in (("a", 90), ("b", 80), ("c", 70)):
        _old_batch(lib, name, age_days=age, size=10)
    entered, release = threading.Event(), threading.Event()
    real = fsops.purge

    def slow(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(fsops, "purge", slow)
    task = asyncio.create_task(purge_expired(lib, retention_days=limits[0], max_bytes=limits[1]))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sorted(b.name for b in _trash_batches(lib)) == ["b", "c"]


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

    def test_without_library_root_moves_a_file_to_the_trash_beside_it(self, tmp_path: Path) -> None:
        """没有库根的目标 (链接树里的指针文件) 挪进它旁边的回收目录; 整目录删除必须有库根."""
        pointer = _write(tmp_path / "links" / "a.strm", b"path")
        fsops.remove(pointer)
        assert not pointer.exists()
        assert [p.read_bytes() for p in (tmp_path / "links" / ".amane_trash").rglob("a.strm")] == [b"path"]
        mine = _write(tmp_path / "links" / "new.zip", b"pack")
        fsops.remove(mine, own_new_file=True)
        assert not list((tmp_path / "links" / ".amane_trash").rglob("new.zip"))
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


@pytest.fixture(params=[False, True], ids=["rename", "hard-link"])
def by_hard_link(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """两种占位方式都跑: Windows 的改名 (遇到已有目标即失败) 与其余系统的硬链接占位; 后者在 Windows 上也能跑 (NTFS 有硬链接)."""
    monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: request.param)
    return bool(request.param)


class TestCrossVolumeFailure:
    @pytest.mark.usefixtures("by_hard_link")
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

        def refuse_link(src: object, dst: object, **_kw: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))

        monkeypatch.setattr(Path, "rename", refuse)
        monkeypatch.setattr(os, "link", refuse_link)

        outcome = delete_target.sync(target, library_root=lib)

        assert outcome.status == "failed"
        assert outcome.error is not None
        assert probe.read_bytes() == b"data"
        # 失败时不留空的批次目录.
        assert _trash_batches(lib) == []


class TestHardLinkClaim:
    """非 Windows 的改名会静默覆盖已有目标, 所以普通文件先用硬链接占位 (已有目标即失败) 再删源."""

    def test_regular_file_goes_through_a_hard_link(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: True)
        linked: list[Path] = []
        real_link = os.link

        def spy(src: str | os.PathLike[str], dst: str | os.PathLike[str], **kw: Any) -> None:
            linked.append(Path(dst))
            real_link(src, dst, **kw)

        monkeypatch.setattr(os, "link", spy)
        lib = tmp_path / "lib"
        target = _write(lib / "a.nfo", b"payload")

        assert delete_target.sync(target, library_root=lib).status == "deleted"

        (batch_dir,) = _trash_batches(lib)
        assert linked == [batch_dir / "a.nfo"]
        assert (batch_dir / "a.nfo").read_bytes() == b"payload"
        assert not target.exists()

    def test_link_failure_falls_back_to_rename(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: True)

        def unsupported(src: object, dst: object, **_kw: object) -> None:
            raise OSError(errno.EPERM, "hard links not supported", str(src))

        monkeypatch.setattr(os, "link", unsupported)
        lib = tmp_path / "lib"
        target = _write(lib / "a.nfo", b"payload")

        assert delete_target.sync(target, library_root=lib).status == "deleted"

        (batch_dir,) = _trash_batches(lib)
        assert (batch_dir / "a.nfo").read_bytes() == b"payload"
        assert not target.exists()

    def test_source_that_cannot_be_unlinked_leaves_no_second_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: True)
        lib = tmp_path / "lib"
        target = _write(lib / "a.nfo", b"payload")
        real_unlink = Path.unlink

        def locked(self: Path, missing_ok: bool = False) -> None:
            if self == target:
                raise PermissionError(32, "in use", str(self))
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", locked)

        outcome = delete_target.sync(target, library_root=lib)

        assert outcome.status == "failed"
        assert target.read_bytes() == b"payload"
        assert not list((lib / TRASH_DIRNAME).rglob("a.nfo"))

    def test_existing_destination_is_never_overwritten_by_link(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: True)
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        batch_dir = batch.directory(lib / TRASH_DIRNAME)
        _write(batch_dir / "a.nfo", b"old")
        target = _write(lib / "a.nfo", b"new")

        assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"

        assert (batch_dir / "a.nfo").read_bytes() == b"old"


class TestSameNameInBatch:
    """同一路径在同一批次里再次删除: 另开溢出批次, 批次里的相对路径始终等于原路径, 两份都能还原回原名."""

    def test_second_delete_goes_to_an_overflow_batch_with_the_original_name(
        self, tmp_path: Path, by_hard_link: bool
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        first = _write(lib / "Studio" / "movie.nfo", b"one")
        assert delete_target.sync(first, library_root=lib, batch=batch).status == "deleted"
        again = _write(lib / "Studio" / "movie.nfo", b"two")

        outcome = delete_target.sync(again, library_root=lib, batch=batch)

        assert outcome.status == "deleted"
        assert not again.exists()
        primary, overflow = _trash_batches(lib)
        assert overflow.name == f"{primary.name}-1"
        assert (primary / "Studio" / "movie.nfo").read_bytes() == b"one"
        assert (overflow / "Studio" / "movie.nfo").read_bytes() == b"two"
        for batch_dir in (primary, overflow):
            manifest = TrashBatchManifest.model_validate_json((batch_dir / BATCH_MANIFEST_NAME).read_text("utf-8"))
            assert manifest.kind is TrashBatchKind.DELETE
        assert [i.stored for i in _ledger(overflow)] == [f"{overflow.name}/Studio/movie.nfo"]
        assert batch.names == [primary.name, overflow.name]
        # 没有改名: 回收目录里不会出现带后缀的文件.
        assert not list((lib / TRASH_DIRNAME).rglob("movie (*"))

    def test_both_copies_restore_to_the_original_name(self, tmp_path: Path, by_hard_link: bool) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "movie.nfo", b"one"), library_root=lib, batch=batch).status == "deleted"
        assert delete_target.sync(_write(lib / "movie.nfo", b"two"), library_root=lib, batch=batch).status == "deleted"
        primary, overflow = _trash_batches(lib)

        first = restore_from_trash.sync(
            lib, [RestoreItem(batch=overflow.name, path="movie.nfo")], TrashBatch.start(TrashBatchKind.RESTORE)
        )
        assert [r.outcome for r in first] == [RestoreOutcome.RESTORED]
        assert (lib / "movie.nfo").read_bytes() == b"two"

        # 原位置被占时按现有逻辑: 先把占着的挪进新的还原批次, 再还原.
        second = restore_from_trash.sync(
            lib, [RestoreItem(batch=primary.name, path="movie.nfo")], TrashBatch.start(TrashBatchKind.RESTORE)
        )
        assert [r.outcome for r in second] == [RestoreOutcome.RESTORED]
        assert (lib / "movie.nfo").read_bytes() == b"one"
        assert sorted(p.name for p in (lib).iterdir() if p.is_file()) == ["movie.nfo"]
        restored_over = [p for p in (lib / TRASH_DIRNAME).rglob("movie.nfo") if p.read_bytes() == b"two"]
        assert len(restored_over) == 1

    def test_third_delete_takes_the_next_overflow_batch(self, tmp_path: Path, by_hard_link: bool) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        for content in (b"1", b"2", b"3"):
            target = _write(lib / "a.strm", content)
            assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"
        batches = _trash_batches(lib)
        assert [(b / "a.strm").read_bytes() for b in batches] == [b"1", b"2", b"3"]

    def test_free_names_still_use_the_primary_batch(self, tmp_path: Path, by_hard_link: bool) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "a.nfo"), library_root=lib, batch=batch).status == "deleted"
        assert delete_target.sync(_write(lib / "a.nfo"), library_root=lib, batch=batch).status == "deleted"
        assert delete_target.sync(_write(lib / "b.nfo"), library_root=lib, batch=batch).status == "deleted"
        primary, overflow = _trash_batches(lib)
        assert sorted(p.name for p in primary.iterdir() if not p.name.startswith(".amane-")) == ["a.nfo", "b.nfo"]
        assert [p.name for p in overflow.iterdir() if not p.name.startswith(".amane-")] == ["a.nfo"]

    def test_directory_with_a_taken_name_is_not_merged(self, tmp_path: Path, by_hard_link: bool) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        _write(lib / "work" / "x.jpg", b"1")
        assert delete_target.sync(lib / "work", library_root=lib, batch=batch).status == "deleted"
        _write(lib / "work" / "y.jpg", b"2")
        assert delete_target.sync(lib / "work", library_root=lib, batch=batch).status == "deleted"
        primary, overflow = _trash_batches(lib)
        assert [p.name for p in (primary / "work").iterdir()] == ["x.jpg"]
        assert [p.name for p in (overflow / "work").iterdir()] == ["y.jpg"]

    def test_name_taken_before_the_link_goes_to_the_overflow_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """硬链接占位是原子的: 占位前一刻别人占了名字, 链接失败, 我的进溢出批次, 对方的不动."""
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: True)
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        target = _write(lib / "a.nfo", b"new")
        batch_dir = batch.directory(lib / TRASH_DIRNAME)
        taken = batch_dir / "a.nfo"
        real_link = os.link

        def late_link(src: str | os.PathLike[str], dst: str | os.PathLike[str], **kw: Any) -> None:
            if Path(dst) == taken and not taken.exists():
                _write(taken, b"other")
            real_link(src, dst, **kw)

        monkeypatch.setattr(os, "link", late_link)

        assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"

        assert taken.read_bytes() == b"other"
        assert (batch_dir.parent / f"{batch_dir.name}-1" / "a.nfo").read_bytes() == b"new"

    @pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 的改名保证不覆盖已有目标")
    def test_name_taken_between_check_and_rename_is_refused_by_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: False)
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        target = _write(lib / "a.nfo", b"new")
        batch_dir = batch.directory(lib / TRASH_DIRNAME)
        taken = batch_dir / "a.nfo"
        real_lexists = os.path.lexists

        def late_lexists(path: str | os.PathLike[str]) -> bool:
            if Path(path) == taken and not taken.exists():
                _write(taken, b"other")
                return False
            return real_lexists(path)

        monkeypatch.setattr("amane.library.recycle.os.path.lexists", late_lexists)

        assert delete_target.sync(target, library_root=lib, batch=batch).status == "deleted"

        assert taken.read_bytes() == b"other"
        assert (batch_dir.parent / f"{batch_dir.name}-1" / "a.nfo").read_bytes() == b"new"

    @pytest.mark.parametrize("is_dir", [False, True])
    def test_fallback_rename_does_not_rely_on_the_platform_refusing_to_overwrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_dir: bool
    ) -> None:
        """硬链接不可用时退回先查后改名. 模拟 Linux 的改名语义 (静默覆盖已有文件与空目录): 第二次删同一路径照样进溢出批次."""
        monkeypatch.setattr("amane.library.recycle._claims_by_hard_link", lambda: False)

        def linux_rename(self: Path, dest: str | os.PathLike[str]) -> Path:
            target = Path(dest)
            if self.is_dir() and target.is_dir():
                if any(target.iterdir()):
                    raise OSError(errno.ENOTEMPTY, "Directory not empty", str(dest))
                target.rmdir()
            else:
                target.unlink(missing_ok=True)
            os.rename(self, target)  # noqa: PTH104 Path.rename 已被打桩
            return target

        monkeypatch.setattr(Path, "rename", linux_rename)
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        name = "work" if is_dir else "a.nfo"

        def make(content: bytes) -> Path:
            return _write(lib / name / "x.bin", content).parent if is_dir else _write(lib / name, content)

        assert delete_target.sync(make(b"one"), library_root=lib, batch=batch).status == "deleted"
        assert delete_target.sync(make(b"two"), library_root=lib, batch=batch).status == "deleted"

        primary, overflow = _trash_batches(lib)
        inside = Path(name) / "x.bin" if is_dir else Path(name)
        assert (primary / inside).read_bytes() == b"one"
        assert (overflow / inside).read_bytes() == b"two"

    def test_overflow_is_capped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_hard_link: bool) -> None:
        monkeypatch.setattr("amane.library.recycle.MAX_OVERFLOW_BATCHES", 2)
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        for _ in range(3):
            assert delete_target.sync(_write(lib / "a.nfo"), library_root=lib, batch=batch).status == "deleted"

        extra = _write(lib / "a.nfo", b"keep me")
        outcome = delete_target.sync(extra, library_root=lib, batch=batch)

        assert outcome.status == "failed"
        assert extra.read_bytes() == b"keep me"
        assert len(_trash_batches(lib)) == 3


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

    def _junction_in_a_batch(self, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
        """批次里头一项是指向库内目录的 junction: 清理整个批次时由 ``remove_any`` 处理它."""
        lib, keep = self._library(tmp_path)
        dropped = delete_target.sync(_write(lib / "Movies" / "old.mp4", b"x"), library_root=lib)
        assert dropped.moved is not None
        batch = next(p for p in dropped.moved[1].parents if p.parent == lib / TRASH_DIRNAME)
        junction = batch / "0jump"
        _junction_into(junction, lib / "Movies")
        return lib, keep, batch, junction

    def test_junction_in_a_batch_that_is_a_volume_mount_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib, keep, batch, _junction = self._junction_in_a_batch(tmp_path)

        def refuse(path: Path) -> None:
            raise OSError(errno.EBUSY, "是卷挂载点", str(path))

        monkeypatch.setattr(fsops, "refuse_volume_mount", refuse)

        assert delete_target.sync(batch, library_root=lib).status == "failed"
        assert list((lib / TRASH_DIRNAME).glob("*/0jump")) and keep.read_bytes() == b"precious"

    def test_junction_in_a_batch_asks_before_it_is_removed(self, tmp_path: Path) -> None:
        lib, keep, batch, _junction = self._junction_in_a_batch(tmp_path)

        def stop_at_the_first_removal() -> None:
            if not batch.exists():  # 批次改名以后的第一次就是要删头一项了
                raise OSError("停")

        outcome = delete_target.sync(batch, library_root=lib, on_file=stop_at_the_first_removal)

        assert outcome.status == "failed"
        assert list((lib / TRASH_DIRNAME).glob("*/0jump")) and keep.read_bytes() == b"precious"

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

    def test_manual_purge_keeps_the_content_while_test_mode_is_on(
        self, tmp_path: Path, test_mode_journal: ChangeJournal
    ) -> None:
        """手动清理回收站在测试模式下不真删: 内容挪进存放处."""
        lib = tmp_path / "lib"
        _old_batch(lib, "drop", age_days=1, size=7)

        summary = purge_batches.sync(lib, ["drop"], reason="手动清理")

        assert (summary.batches, summary.failed) == (1, [])
        assert _trash_batches(lib) == []
        assert [p.read_bytes() for p in (lib / ".amane_undo").rglob("a.bin")] == [b"z" * 7]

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
    """清理先把批次改名成 ``.purging-*`` 再删, 清单最后删: 中途失败 (文件被占用) 时它仍带清单、列得出来、下一轮重试."""

    def test_partial_failure_keeps_manifest_and_ledger_then_retry_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start(TrashBatchKind.DELETE, task_id=7)
        for name in ("a.bin", "b.bin", "c.bin"):
            assert delete_target.sync(_write(lib / name, b"zzzz"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        purging = batch_dir.with_name(f"{PURGING_PREFIX}{batch_dir.name}")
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
        assert not batch_dir.exists()
        assert _manifest_and_ledger_intact(purging)
        assert (purging / "b.bin").is_file()
        assert not (purging / "a.bin").exists()
        listing = list_image_trash.sync(lib)
        assert [(b.name, [e.path for e in b.entries]) for b in listing.batches] == [(purging.name, ["b.bin", "c.bin"])]

        monkeypatch.setattr(fsops, "rmtree_nofollow", real)
        retry = purge_expired.sync(lib, retention_days=30, max_bytes=0, now=now)

        assert retry.batches == 1
        assert not purging.exists()
        assert _trash_batches(lib) == []

    def test_deletes_during_a_purge_go_to_a_fresh_batch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        assert delete_target.sync(_write(lib / "a.bin"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        monkeypatch.setattr(
            fsops, "rmtree_nofollow", lambda path: (_ for _ in ()).throw(PermissionError(32, "in use", str(path)))
        )
        assert purge_batches.sync(lib, [batch_dir.name], reason="t").failed

        assert delete_target.sync(_write(lib / "b.bin"), library_root=lib, batch=batch).status == "deleted"

        purging = lib / TRASH_DIRNAME / f"{PURGING_PREFIX}{batch_dir.name}"
        assert [p.name for p in purging.iterdir() if not p.name.startswith(".amane-")] == ["a.bin"]
        (fresh,) = [b for b in _trash_batches(lib) if not b.name.startswith(PURGING_PREFIX)]
        assert (fresh / "b.bin").is_file()
        assert (fresh / BATCH_MANIFEST_NAME).is_file()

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
        (left,) = _trash_batches(lib)
        assert left.name == f"{PURGING_PREFIX}{batch_dir.name}"
        assert _manifest_and_ledger_intact(left)

    def test_panel_clear_of_a_batch_keeps_manifest_last_and_retries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib = tmp_path / "lib"
        batch = RecycleBatch.start()
        for name in ("a.bin", "b.bin"):
            assert delete_target.sync(_write(lib / name, b"zz"), library_root=lib, batch=batch).status == "deleted"
        (batch_dir,) = _trash_batches(lib)
        real_unlink = os.unlink

        def locked(path: str | os.PathLike[str], *args: Any, **kw: Any) -> None:
            if Path(path).name == "b.bin":
                raise PermissionError(32, "in use", str(path))
            real_unlink(path, *args, **kw)

        monkeypatch.setattr(os, "unlink", locked)
        failed = delete_target.sync(batch_dir, library_root=lib)
        monkeypatch.setattr(os, "unlink", real_unlink)

        assert failed.status == "failed"
        (left,) = _trash_batches(lib)
        assert left.name == f"{PURGING_PREFIX}{batch_dir.name}"
        assert _manifest_and_ledger_intact(left)
        assert [p.name for p in left.iterdir() if not p.name.startswith(".amane-")] == ["b.bin"]

        again = delete_target.sync(left, library_root=lib)

        assert again.status == "deleted"
        assert _trash_batches(lib) == []


class TestBatchDirectoryThatIsALink:
    """批次目录本身是 junction / 符号链接: 顺着它进去删的是链接指向的库内容. 任何清理入口都只能拒绝或只删链接."""

    @staticmethod
    def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
        lib = tmp_path / "lib"
        film = _write(lib / "rescued" / "Movie" / "film.mp4", b"precious")
        old = datetime.now(UTC) - timedelta(days=90)
        (lib / "rescued" / "Movie" / BATCH_MANIFEST_NAME).write_text(
            json.dumps({"kind": "delete", "started_at": old.isoformat()}), encoding="utf-8"
        )
        link = lib / TRASH_DIRNAME / "linked"
        link.parent.mkdir(parents=True)
        _junction_into(link, lib / "rescued" / "Movie")
        return lib, film, link

    def test_background_purge_does_not_follow_the_junction(self, tmp_path: Path) -> None:
        lib, film, link = self._setup(tmp_path)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0)

        assert summary.batches == 0
        assert film.read_bytes() == b"precious"
        assert os.path.lexists(link)

    def test_manual_purge_refuses_the_junction(self, tmp_path: Path) -> None:
        lib, film, _link = self._setup(tmp_path)

        summary = purge_batches.sync(lib, ["linked"], reason="t")

        assert summary.batches == 0
        assert len(summary.failed) == 1
        assert film.read_bytes() == b"precious"

    def test_panel_clear_removes_only_the_link(self, tmp_path: Path) -> None:
        lib, film, link = self._setup(tmp_path)

        outcome = delete_target.sync(link, library_root=lib)

        assert outcome.status == "deleted"
        assert not os.path.lexists(link)
        assert film.read_bytes() == b"precious"
        assert (film.parent / BATCH_MANIFEST_NAME).is_file()

    def test_remove_batch_refuses_a_junction_directly(self, tmp_path: Path) -> None:
        _lib, film, link = self._setup(tmp_path)
        removed: list[Path] = []

        with pytest.raises(ValueError, match="链接"):
            remove_batch(link, removed.append, check_child=lambda _p: None)

        assert removed == []
        assert os.path.lexists(link)
        assert film.read_bytes() == b"precious"

    def test_remove_batch_refuses_a_symlink_directly(self, tmp_path: Path) -> None:
        target = tmp_path / "real"
        _write(target / "x.bin")
        link = tmp_path / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("不能建符号链接")

        with pytest.raises(ValueError, match="链接"):
            remove_batch(link, lambda _p: None, check_child=lambda _p: None)

        assert (target / "x.bin").is_file()

    def test_listing_and_restore_do_not_use_a_linked_batch(self, tmp_path: Path) -> None:
        lib, film, _link = self._setup(tmp_path)
        (lib / "rescued" / "Movie" / BATCH_MANIFEST_NAME).write_text(
            json.dumps({"kind": "delete", "started_at": datetime.now(UTC).isoformat()}), encoding="utf-8"
        )

        assert list_image_trash.sync(lib).batches == []
        results = restore_from_trash.sync(
            lib, [RestoreItem(batch="linked", path="film.mp4")], TrashBatch.start(TrashBatchKind.RESTORE)
        )

        assert [r.outcome for r in results] == [RestoreOutcome.FAILED]
        assert film.read_bytes() == b"precious"


class TestPurgeRefusalIsReportedNotRaised:
    """回收目录是链接 (junction) 时, 清理逐批记失败, 不把异常抛出去 (否则整轮后台清理与接口都崩)."""

    def test_trash_that_is_a_junction_is_a_failure_not_an_exception(self, tmp_path: Path) -> None:
        lib = tmp_path / "lib"
        elsewhere = tmp_path / "elsewhere"
        stray = elsewhere / "old"
        _write(stray / "x.bin", b"zz")
        (stray / BATCH_MANIFEST_NAME).write_text(
            json.dumps({"kind": "delete", "started_at": (datetime.now(UTC) - timedelta(days=90)).isoformat()}),
            encoding="utf-8",
        )
        lib.mkdir()
        _junction_into(lib / TRASH_DIRNAME, elsewhere)

        expired = purge_expired.sync(lib, retention_days=30, max_bytes=0)
        manual = purge_batches.sync(lib, ["old"], reason="t")

        assert expired.batches == 0
        assert len(expired.failed) == 1
        assert manual.batches == 0
        assert len(manual.failed) == 1
        assert (stray / "x.bin").read_bytes() == b"zz"

    def test_a_refused_batch_does_not_stop_the_rest(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        lib = tmp_path / "lib"
        _old_batch(lib, "first", age_days=90, size=10)
        _old_batch(lib, "second", age_days=80, size=10)
        real = fsops.purge

        def refusing(path: Path, **kw: Any) -> None:
            if path.name == "first":
                raise ValueError("拒绝清理: test")
            real(path, **kw)

        monkeypatch.setattr(fsops, "purge", refusing)

        summary = purge_expired.sync(lib, retention_days=30, max_bytes=0)

        assert (summary.batches, len(summary.failed)) == (1, 1)
        assert [p.name for p in _trash_batches(lib)] == ["first"]

        summary = purge_batches.sync(lib, ["first"], reason="t")
        assert (summary.batches, len(summary.failed)) == (0, 1)


class TestReparseDetection:
    """只认真正的链接 (符号链接、junction、挂载点); 云盘占位符、去重标记等别的重解析点不算, 不能误拒."""

    @pytest.mark.parametrize(
        ("tag", "attributes", "expected"),
        [
            (0xA000000C, 0x400, True),  # IO_REPARSE_TAG_SYMLINK
            (0xA0000003, 0x400, True),  # IO_REPARSE_TAG_MOUNT_POINT (junction)
            (0x9000001A, 0x400, False),  # OneDrive 云文件
            (0x80000013, 0x400, False),  # 去重
            (0, 0, False),
        ],
    )
    def test_directory_with_reparse_tag(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: int, attributes: int, expected: bool
    ) -> None:
        fake = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=tag, st_file_attributes=attributes)
        monkeypatch.setattr(os, "lstat", lambda _path: fake)

        assert is_reparse(tmp_path / "x") is expected

    def test_symlink_mode_counts(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        fake = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        monkeypatch.setattr(os, "lstat", lambda _path: fake)

        assert is_reparse(tmp_path / "x") is True

    def test_store_with_cloud_placeholder_ancestor_is_not_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        lib = tmp_path / "lib"
        victim = _write(lib / TRASH_DIRNAME / "b1" / "x.bin")
        real = os.lstat
        cloud = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0x9000001A, st_file_attributes=0x400)

        def fake(path: str | os.PathLike[str], *args: Any, **kw: Any) -> Any:
            return cloud if Path(path).name == "b1" else real(path, *args, **kw)

        monkeypatch.setattr("amane.library.recycle.os.lstat", fake)

        assert store_refusal(victim, lib) is None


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
