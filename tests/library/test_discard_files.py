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
from amane.library.rar import RarTool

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
        return files.precheck_sources(list(sources), self.root, 3)

    def pack(self, plan: PackPlan) -> None:
        files.pack_and_verify(plan, self.root, self.tool, cancel=self.cancel, log=lambda _: None)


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

    planned = files.plan_archive_path(video, lib, tmp_path / "upload")

    assert planned == tmp_path / "upload" / "lib" / "X" / "ABC-123" / "ABC-123.rar"


def test_plan_archive_path_outside_parent_uses_library_name(tmp_path: Path) -> None:
    lib = tmp_path / "media" / "JAV"
    video = lib / "X" / "ABC-123" / "ABC-123.cd1.mp4"
    video.parent.mkdir(parents=True)
    root = tmp_path / "other" / "upload"

    planned = files.plan_archive_path(video, lib, root)

    assert planned == root / "JAV" / "X" / "ABC-123" / "ABC-123.cd1.rar"


def test_plan_archive_path_video_directly_in_parent(tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mkv"
    video.write_bytes(b"x")

    assert files.plan_archive_path(video, tmp_path / "lib", tmp_path / "upload") == tmp_path / "upload" / "ABC-123.rar"


def test_plan_archive_path_rejects_video_outside_library(tmp_path: Path) -> None:
    video = tmp_path / "stray" / "a.mp4"
    video.parent.mkdir()
    video.write_bytes(b"x")
    root = tmp_path / "elsewhere" / "upload"

    with pytest.raises(DiscardError, match="不在媒体库内"):
        files.plan_archive_path(video, tmp_path / "lib", root)


def _link_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("本机不允许创建符号链接")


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


def test_check_archive_root_follows_links_into_library(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    link = tmp_path / "link-to-lib"
    _link_or_skip(link, lib)

    with pytest.raises(DiscardError, match="不能在媒体库之内"):
        files.check_archive_root(str(link), [lib])


def test_precheck_builds_plan_next_to_target(world: _World) -> None:
    source = world.source()

    (plan,) = world.plans(source)

    assert plan.archive == world.root / "lib" / "ABC-123" / "ABC-123.rar"
    assert plan.partial.parent == plan.archive.parent
    assert plan.partial.name.startswith(".ABC-123.") and plan.partial.name.endswith(".partial.rar")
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


def test_precheck_rejects_links(world: _World) -> None:
    real = world.source("L1", subtitle=False)
    link = world.folder / "L1-link.mp4"
    try:
        link.symlink_to(real.video)
    except OSError:
        pytest.skip("本机不允许创建符号链接")

    with pytest.raises(DiscardError, match="链接"):
        world.plans(SourceFile(1, world.lib, link))


def test_required_free_bytes_grows_with_recovery_record() -> None:
    assert files.required_free_bytes(1000, 3) == int(1000 * 1.05)
    assert files.required_free_bytes(1000, 10) > files.required_free_bytes(1000, 3)


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        ([("ABC-123.mp4", 1000), ("ABC-123.srt", 8)], None),
        ([("ABC-123.srt", 8), ("ABC-123.mp4", 1000)], None),
        ([("ABC-123.mp4", 1001), ("ABC-123.srt", 8)], "字节数"),
        ([("ABC-123.mp4", 1000)], "内容与原文件不符"),
        ([("ABC-123.mp4", 1000), ("ABC-123.srt", 8), ("extra.bin", 1)], "内容与原文件不符"),
        ([("ABC-123.mp4", 1000), ("OTHER.srt", 8)], "内容与原文件不符"),
        ([("ABC-123.mp4", 1000), ("ABC-123.mp4", 1000), ("ABC-123.srt", 8)], "重复"),
        ([], "内容与原文件不符"),
    ],
)
def test_verify_entries(world: _World, listed: list[tuple[str, int]], message: str | None) -> None:
    source = world.source()
    (plan,) = world.plans(source)
    plan.snapshots[source.video] = files.FileSnapshot(1000, 0)
    plan.snapshots[source.subtitles[0]] = files.FileSnapshot(8, 0)

    if message is None:
        files.verify_entries(plan, listed)
    else:
        with pytest.raises(DiscardError, match=message):
            files.verify_entries(plan, listed)


def test_pack_and_verify_success(world: _World) -> None:
    source = world.source()
    (plan,) = world.plans(source)

    world.pack(plan)

    assert plan.partial.is_file() and not plan.archive.exists()
    assert plan.created_dirs == [world.root / "lib", world.root / "lib" / "ABC-123"]
    _untouched(source)


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("pack_fails", "退出码 5"),
        ("test_fails", "退出码 3"),
        ("list_wrong_size", "字节数"),
        ("list_extra", "内容与原文件不符"),
        ("list_missing", "内容与原文件不符"),
        ("list_garbage", "没有条目"),
        ("mutate_source", "字节数|被改动"),
    ],
)
def test_pack_and_verify_failure_leaves_originals_and_no_leftovers(
    world: _World, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    source = world.source()
    (plan,) = world.plans(source)
    monkeypatch.setenv("FAKE_RAR_MODE", mode)

    with pytest.raises(DiscardError, match=message):
        world.pack(plan)

    assert not plan.partial.exists() and not plan.archive.exists()
    if mode != "mutate_source":
        _untouched(source)
    else:  # 替身在这个模式里故意改了源文件; 要紧的是校验把它认了出来, 且没有留下压缩包
        assert source.video.read_bytes().startswith(VIDEO_BYTES)
    files.discard_all([plan])
    assert not (world.root / "lib").exists()  # 本次新建的空目录一并清掉
    assert world.root.is_dir()


def test_pack_and_verify_stops_on_cancel(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    source = world.source()
    (plan,) = world.plans(source)
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")
    threading.Timer(0.8, world.cancel.set).start()

    with pytest.raises(files.RarCancelled):
        world.pack(plan)

    assert not plan.partial.exists()
    _untouched(source)


def test_finalize_archives_never_overwrites(world: _World) -> None:
    first = world.source("A1", subtitle=False)
    second = world.source("A2", subtitle=False)
    plans = world.plans(first, second)
    for plan in plans:
        world.pack(plan)
    plans[1].archive.write_bytes(b"someone else's archive")

    with pytest.raises(DiscardError, match="已全部撤掉"):
        files.finalize_archives(plans)

    assert plans[1].archive.read_bytes() == b"someone else's archive"
    assert not plans[0].archive.exists()
    assert not plans[0].partial.exists() and not plans[1].partial.exists()
    _untouched(first)
    _untouched(second)


def test_finalize_archives_renames_all(world: _World) -> None:
    plans = world.plans(world.source("A1", subtitle=False), world.source("A2", subtitle=False))
    for plan in plans:
        world.pack(plan)

    files.finalize_archives(plans)

    assert all(plan.archive.is_file() and not plan.partial.exists() for plan in plans)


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
    files.finalize_archives([plan])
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
    [("extract_extra", "记录不符"), ("extract_short", "字节数"), ("test_fails", "退出码 3")],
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
    real = fsops.raw_move
    calls = 0

    def flaky(source: Path, dest: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk error")
        real(source, dest)

    monkeypatch.setattr(fsops, "raw_move", flaky)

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


def test_is_link_on_plain_file_and_missing(tmp_path: Path) -> None:
    plain = tmp_path / "a.mp4"
    plain.write_bytes(b"x")

    assert not files.is_link(plain)
    assert not files.is_link(tmp_path / "missing")
    if os.name != "nt":
        link = tmp_path / "l.mp4"
        link.symlink_to(plain)
        assert files.is_link(link)
