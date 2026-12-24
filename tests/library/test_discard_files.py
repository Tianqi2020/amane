"""弃置的文件侧: 压缩包位置、预检、打包校验、暂存放回. 任何校验失败原文件必须一个字节都不动."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from amane.library import discard as files
from amane.library import fsops
from amane.library.discard import DiscardError, PackPlan, SourceFile
from amane.library.journal import ChangeJournal
from amane.library.pack_io import draft_pack, place_drafts, write_draft
from amane.library.rar import RarTool
from amane.library.recycle import RecycleBatch, TrashBatchKind
from amane.library.trash import RestoreItem, RestoreOutcome, TrashBatch, list_image_trash, restore_from_trash
from tests.helpers import requires_symlink

VIDEO_BYTES = b"video" * 200
SUB_BYTES = b"subtitle"


class _World:
    """库在 ``tmp/lib``, 等待上传文件夹在 ``tmp/upload`` (它的父目录 ``tmp`` 包着库)."""

    def __init__(self, tmp_path: Path, rar: str) -> None:
        self.tmp = tmp_path
        self.lib = tmp_path / "lib"
        self.root = tmp_path / "upload"
        self.folder = self.lib / "ABC-123"
        self.folder.mkdir(parents=True)
        self.root.mkdir()
        self.tool = RarTool(rar, password="", recovery_percent=3)
        self.cancel = threading.Event()

    def source(self, stem: str = "ABC-123", *, subtitle: bool = True) -> SourceFile:
        video = self.folder / f"{stem}.mp4"
        video.write_bytes(VIDEO_BYTES)
        subtitles: tuple[Path, ...] = ()
        if subtitle:
            sub = self.folder / f"{stem}.srt"
            sub.write_bytes(SUB_BYTES)
            subtitles = (sub,)
        return SourceFile(library_id=1, library_root=self.lib, video=video, subtitles=subtitles)

    def plans(self, *sources: SourceFile) -> list[PackPlan]:
        return files.precheck_sources(list(sources), self.root, 3, [s.video.stem for s in sources])

    def pack(self, plan: PackPlan) -> None:
        draft = draft_pack(plan.archive, [(m.name, m) for m in plan.source.members], root=self.root)
        write_draft(draft, self.tool, cancel=self.cancel, log=lambda _: None)
        place_drafts([draft])


@pytest.fixture
def world(tmp_path: Path, fake_rar: str) -> _World:
    return _World(tmp_path, fake_rar)


def _untouched(source: SourceFile) -> None:
    assert source.video.read_bytes() == VIDEO_BYTES
    for sub in source.subtitles:
        assert sub.read_bytes() == SUB_BYTES


def test_plan_archive_path_under_parent_of_archive_root(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    video = lib / "X" / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir(parents=True)

    planned = files.plan_archive_path(video, lib, tmp_path / "upload", "ABC-123")

    assert planned == tmp_path / "upload" / "lib" / "X" / "ABC-123" / "ABC-123.rar"


def test_plan_archive_path_outside_parent_uses_library_name(tmp_path: Path) -> None:
    lib = tmp_path / "media" / "JAV"
    video = lib / "X" / "ABC-123" / "ABC-123.cd1.mp4"
    video.parent.mkdir(parents=True)
    root = tmp_path / "other" / "upload"

    planned = files.plan_archive_path(video, lib, root, "ABC-123-CD1")

    assert planned == root / "JAV" / "X" / "ABC-123" / "ABC-123-CD1.rar"


def test_plan_archive_path_video_directly_in_parent(tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mkv"
    video.write_bytes(b"x")

    planned = files.plan_archive_path(video, tmp_path / "lib", tmp_path / "upload", "ABC-123")

    assert planned == tmp_path / "upload" / "ABC-123.rar"


def test_plan_archive_path_rejects_video_outside_library(tmp_path: Path) -> None:
    video = tmp_path / "stray" / "a.mp4"
    video.parent.mkdir()
    video.write_bytes(b"x")
    root = tmp_path / "elsewhere" / "upload"

    with pytest.raises(DiscardError, match="不在媒体库内"):
        files.plan_archive_path(video, tmp_path / "lib", root, "a")


def test_check_archive_root(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    ok = tmp_path / "upload"
    ok.mkdir()
    (tmp_path / "plain-file").write_text("x")
    cases: list[tuple[str, str]] = [
        ("", "尚未设置"),
        ("relative/dir", "绝对路径"),
        (str(lib), "不能在媒体库之内"),
        (str(lib / "sub"), "不能在媒体库之内"),
        (str(tmp_path), "不能把媒体库包在里面"),
        (str(tmp_path / "missing"), "不存在或不是目录"),
        (str(tmp_path / "plain-file"), "不存在或不是目录"),
    ]
    for value, message in cases:
        with pytest.raises(DiscardError, match=message):
            files.check_archive_root(value, [lib])

    assert files.check_archive_root(str(ok), [lib]) == ok


@requires_symlink
def test_check_archive_root_follows_links_into_library(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    link = tmp_path / "link-to-lib"
    link.symlink_to(lib, target_is_directory=True)

    with pytest.raises(DiscardError, match="不能在媒体库之内"):
        files.check_archive_root(str(link), [lib])


def test_precheck_builds_plan_next_to_target(world: _World) -> None:
    source = world.source()

    (plan,) = world.plans(source)

    assert plan.archive == world.root / "lib" / "ABC-123" / "ABC-123.rar"
    assert plan.total_size == len(VIDEO_BYTES) + len(SUB_BYTES)
    assert not plan.archive.parent.exists()  # 预检不建任何东西


def test_precheck_refusals(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    def strm() -> SourceFile:
        src = world.source("S1", subtitle=False)
        pointer = src.video.with_suffix(".strm")
        pointer.write_text("http://x")
        return SourceFile(1, world.lib, pointer)

    def missing() -> SourceFile:
        src = world.source("M1", subtitle=False)
        src.video.unlink()
        return src

    def missing_subtitle() -> SourceFile:
        src = world.source("M2")
        src.subtitles[0].unlink()
        return src

    def reserved() -> SourceFile:
        hidden = world.lib / ".amane_undo" / "1-abc"
        hidden.mkdir(parents=True)
        video = hidden / "R1.mp4"
        video.write_bytes(VIDEO_BYTES)
        return SourceFile(1, world.lib, video)

    def outside_library() -> SourceFile:
        video = world.tmp / "stray" / "O1.mp4"
        video.parent.mkdir()
        video.write_bytes(VIDEO_BYTES)
        return SourceFile(1, world.lib, video)

    def archive_exists() -> SourceFile:
        src = world.source("E1", subtitle=False)
        target = world.root / "lib" / "ABC-123" / "E1.rar"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"precious")
        return src

    cases: list[tuple[Callable[[], SourceFile], str]] = [
        (strm, r"\.strm"),
        (missing, "不在磁盘上"),
        (missing_subtitle, "不在磁盘上"),
        (reserved, "保留目录"),
        (outside_library, "媒体库之外"),
        (archive_exists, "压缩包已存在, 不覆盖"),
    ]
    for build, message in cases:
        with pytest.raises(DiscardError, match=message):
            world.plans(build())

    precious = world.root / "lib" / "ABC-123" / "E1.rar"
    assert precious.read_bytes() == b"precious"


def test_precheck_rejects_two_videos_sharing_one_archive(world: _World) -> None:
    first = world.source("DUP", subtitle=False)
    second = SourceFile(1, world.lib, world.folder / "DUP.mkv")
    second.video.write_bytes(VIDEO_BYTES)

    with pytest.raises(DiscardError, match="同一个压缩包"):
        world.plans(first, second)


def test_precheck_rejects_when_free_space_is_short(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    source = world.source()
    free = len(VIDEO_BYTES) + len(SUB_BYTES)  # 不到 1.05 倍
    monkeypatch.setattr(files.shutil, "disk_usage", lambda _path: files.shutil._ntuple_diskusage(free * 10, 0, free))

    with pytest.raises(DiscardError, match="空间不足"):
        world.plans(source)

    _untouched(source)


@requires_symlink
def test_precheck_rejects_links(world: _World) -> None:
    real = world.source("L1", subtitle=False)
    link = world.folder / "L1-link.mp4"
    link.symlink_to(real.video)

    with pytest.raises(DiscardError, match="链接"):
        world.plans(SourceFile(1, world.lib, link))


def test_required_free_bytes_grows_with_recovery_record() -> None:
    assert files.required_free_bytes(1000, 3) == int(1000 * 1.05)
    assert files.required_free_bytes(1000, 10) > files.required_free_bytes(1000, 3)


def test_deleted_originals_are_recycled_under_their_own_names(world: _World) -> None:
    source = world.source()
    plans = world.plans(source)

    assert files.delete_staged(files.stage_sources(plans), plans) == []

    trash = world.lib / ".amane_trash"
    recycled = sorted(p.name for p in trash.rglob("ABC-123*") if p.is_file())
    assert recycled == ["ABC-123.mp4", "ABC-123.srt"]
    ledger = next(trash.rglob(".amane-items.jsonl")).read_text(encoding="utf-8")
    assert files.STAGE_MARK not in ledger


def test_restoring_an_old_staged_record_drops_the_suffix(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    staged = lib / "a" / f"ABC-123.mp4{files.STAGE_MARK}0123abcd"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"v")
    batch = RecycleBatch.start()
    fsops.remove(staged, library_root=lib, batch=batch)
    listing = list_image_trash.sync(lib)
    item = RestoreItem(batch=listing.batches[0].name, path=listing.batches[0].entries[0].path)

    (result,) = restore_from_trash.sync(lib, [item], TrashBatch.start(TrashBatchKind.RESTORE))

    assert result.outcome is RestoreOutcome.RESTORED
    assert (lib / "a" / "ABC-123.mp4").read_bytes() == b"v"
    assert not staged.exists()


def test_stage_and_delete(world: _World) -> None:
    source = world.source()
    plans = world.plans(source)

    staged = files.stage_sources(plans)

    assert {original for original, _ in staged} == {source.video, source.subtitles[0]}
    assert not source.video.exists() and not source.subtitles[0].exists()
    assert all(temp.is_file() and files.STAGE_MARK in temp.name for _, temp in staged)
    assert files.delete_staged(staged, plans) == []
    assert not any(temp.exists() for _, temp in staged)


def test_stage_failure_puts_everything_back(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    first = world.source("A1")
    second = world.source("A2")
    plans = world.plans(first, second)
    real = fsops.raw_move
    calls: list[Path] = []

    def flaky(source: Path, dest: Path) -> None:
        calls.append(source)
        if len(calls) == 3:
            raise PermissionError("file is in use")
        real(source, dest)

    monkeypatch.setattr(fsops, "raw_move", flaky)

    with pytest.raises(DiscardError, match="全部放回"):
        files.stage_sources(plans)

    _untouched(first)
    _untouched(second)
    assert sorted(p.name for p in world.folder.iterdir()) == ["A1.mp4", "A1.srt", "A2.mp4", "A2.srt"]


def test_stage_in_test_mode_is_undoable(world: _World, test_mode_journal: ChangeJournal) -> None:
    source = world.source()
    plans = world.plans(source)

    staged = files.stage_sources(plans)
    assert files.delete_staged(staged, plans) == []

    assert not source.video.exists()
    stored = list((world.lib / ".amane_undo").rglob("*.amane-discard-*"))
    assert len(stored) == 2  # 原件进了存放处, 没有被真删
    assert test_mode_journal.effective_entries()


def test_unstage_reports_what_it_cannot_put_back(world: _World) -> None:
    source = world.source()
    plans = world.plans(source)
    staged = files.stage_sources(plans)
    source.video.write_bytes(b"someone put a new file here")

    stuck = files.unstage(staged, plans)

    assert [name.name for name in stuck] == [temp.name for original, temp in staged if original == source.video]
    assert source.video.read_bytes() == b"someone put a new file here"
    assert source.subtitles[0].read_bytes() == SUB_BYTES


def _archive(world: _World, source: SourceFile) -> tuple[Path, list[tuple[str, int]]]:
    (plan,) = world.plans(source)
    world.pack(plan)
    members = [
        (member.name, len(VIDEO_BYTES) if member == source.video else len(SUB_BYTES)) for member in source.members
    ]
    return plan.archive, members


def test_extract_for_restore_and_place_back(world: _World) -> None:
    source = world.source()
    archive, members = _archive(world, source)
    for member in source.members:
        member.unlink()

    temp = files.extract_for_restore(archive, members, world.tool, cancel=world.cancel, log=lambda _: None)
    files.place_back([(temp / name, world.folder / name) for name, _ in members], [world.lib])
    files.remove_restore_dir(temp)

    _untouched(source)
    assert archive.is_file()  # rar 本身保留
    assert not temp.exists()
    assert [p.name for p in archive.parent.iterdir()] == ["ABC-123.rar"]


@pytest.mark.parametrize(
    ("mode", "message"),
    [("extract_extra", "SHA1SUMS 不符"), ("extract_short", "字节数"), ("test_fails", "退出码 3")],
)
def test_extract_for_restore_rejects_bad_content(
    world: _World, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    source = world.source()
    archive, members = _archive(world, source)
    monkeypatch.setenv("FAKE_RAR_MODE", mode)

    with pytest.raises(DiscardError, match=message):
        files.extract_for_restore(archive, members, world.tool, cancel=world.cancel, log=lambda _: None)

    assert [p.name for p in archive.parent.iterdir()] == ["ABC-123.rar"]  # 临时目录已清掉


def test_extract_for_restore_requires_archive(world: _World) -> None:
    with pytest.raises(DiscardError, match="压缩包不存在"):
        files.extract_for_restore(world.root / "gone.rar", [], world.tool, cancel=world.cancel, log=lambda _: None)


def test_place_back_refuses_occupied_target_before_moving_anything(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    temp = tmp_path / ".amane-restore-x"
    temp.mkdir()
    (temp / "a.mp4").write_bytes(b"a")
    (temp / "a.srt").write_bytes(b"s")
    (lib / "a.srt").write_bytes(b"already here")

    with pytest.raises(DiscardError, match="已被占用"):
        files.place_back([(temp / "a.mp4", lib / "a.mp4"), (temp / "a.srt", lib / "a.srt")], [lib])

    assert (temp / "a.mp4").exists() and not (lib / "a.mp4").exists()
    assert (lib / "a.srt").read_bytes() == b"already here"


def test_place_back_rolls_back_when_a_move_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    temp = tmp_path / ".amane-restore-x"
    temp.mkdir()
    (temp / "a.mp4").write_bytes(b"a")
    (temp / "a.srt").write_bytes(b"s")
    real = fsops.staged_move  # 放回用分段挪动: 目标上不留半截文件
    calls = 0

    def flaky(source: Path, dest: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk error")
        real(source, dest)

    monkeypatch.setattr(fsops, "staged_move", flaky)

    with pytest.raises(DiscardError, match="已退回"):
        files.place_back([(temp / "a.mp4", lib / "a.mp4"), (temp / "a.srt", lib / "a.srt")], [lib])

    assert sorted(p.name for p in temp.iterdir()) == ["a.mp4", "a.srt"]
    assert list(lib.iterdir()) == []


def test_place_back_requires_original_directory(tmp_path: Path) -> None:
    temp = tmp_path / ".amane-restore-x"
    temp.mkdir()
    (temp / "a.mp4").write_bytes(b"a")

    with pytest.raises(DiscardError, match="原目录不存在"):
        files.place_back([(temp / "a.mp4", tmp_path / "lib" / "gone" / "a.mp4")], [tmp_path / "lib"])


def test_remove_restore_dir_only_touches_its_own_temp_dirs(tmp_path: Path) -> None:
    mine = tmp_path / f"{files.RESTORE_DIRNAME_PREFIX}abc"
    other = tmp_path / "keep-me"
    for folder in (mine, other):
        folder.mkdir()
        (folder / "f").write_text("x")

    files.remove_restore_dir(other)
    files.remove_restore_dir(mine)

    assert (other / "f").exists()
    assert not mine.exists()


@requires_symlink
def test_is_link_on_plain_file_and_missing(tmp_path: Path) -> None:
    plain = tmp_path / "a.mp4"
    plain.write_bytes(b"x")

    assert not files.is_link(plain)
    assert not files.is_link(tmp_path / "missing")
    if os.name != "nt":
        link = tmp_path / "l.mp4"
        link.symlink_to(plain)
        assert files.is_link(link)
