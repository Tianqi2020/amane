"""换掉片库里的旧文件与换回去: 成功时各文件在哪, 不该换的不换, 失败时退回, 断线与中断后接着做."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Unpack

import pytest
import pytest_asyncio

from amane.concurrency import detached
from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Original, Cloud115OriginalStatus
from amane.db.transcode_models import (
    ReplaceRule,
    TranscodeJob,
    TranscodeOrigin,
    TranscodeStatus,
    TranscodeStep,
    TranscodeVerdict,
)
from amane.handlers import TranscodeReplaceHandler, TranscodeReplacePayload
from amane.handlers._common import LibraryTaskLocks
from amane.library import fsops
from amane.library.presence import RootState
from amane.library.rules import TRASH_DIRNAME
from amane.transcode import replace as replace_module
from amane.transcode.records import Compared, Swap, TranscodePlan, plan_of
from tests.helpers import LOAD_TOLERANT_TIMEOUT

from .conftest import stuck_stat

if TYPE_CHECKING:
    import threading
    from collections.abc import Awaitable, Callable

    from amane.db.models import MediaFile
    from amane.db.repos.transcode import TranscodeChanges
    from amane.db.repository import Repository
    from amane.handlers import TaskResult, TranscodeReplaceResult
    from amane.media import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")

OLD, NEW = b"old video", b"new and better video"


@dataclass
class Shelf:
    """一部片: 片库里的旧文件, 输出文件夹里转好的, 与各自该在的位置."""

    repo: Repository
    library: Path
    keep: Path
    old: Path
    output: Path
    media: MediaFile
    hot: HotSettings
    store: ResourceStore
    job_ids: list[int] = field(default_factory=list)
    board: replace_module.ReplaceBoard = field(default_factory=replace_module.ReplaceBoard)
    """换文件时没停下的读写; 换一个新的相当于程序重启."""

    async def job(self, **changes: object) -> TranscodeJob:
        values: dict[str, object] = {
            "origin": TranscodeOrigin.PICKED,
            "status": TranscodeStatus.DONE,
            "step": TranscodeStep.FINISHED,
            "number": "ABC-123",
            "source": "/in/ABC-123.mkv",
            "source_size": 99,
            "source_mtime_ns": 1,
            "output": str(self.output),
            "output_size": len(NEW),
            "output_sha1": hashlib.sha1(NEW).hexdigest().upper(),
            "verdict": TranscodeVerdict.BETTER,
            "media_file_id": self.media.id,
            "plan": TranscodePlan(compare=Compared(path=str(self.old), size=len(OLD))).model_dump(mode="json"),
        }
        [job] = await self.repo.add_transcode_jobs([TranscodeJob.model_validate(values | changes)])
        return job

    async def replace(self, *jobs: TranscodeJob, restore: bool = False) -> TaskResult[TranscodeReplaceResult]:
        handler = TranscodeReplaceHandler(self.repo, self.hot, resource_store=self.store, replace_board=self.board)
        return await handler.handle(TranscodeReplacePayload(job_ids=[job.id or 0 for job in jobs], restore=restore))

    async def registered(self) -> tuple[str, int | None, str | None, float | None]:
        media = await self.repo.get_media_file(self.media.id or 0)
        assert media is not None
        return media.path, media.size, media.oshash, media.duration

    async def now(self, job: TranscodeJob) -> TranscodeJob:
        row = await self.repo.transcode_job(job.id or 0)
        assert row is not None
        return row

    def files(self) -> dict[str, bytes]:
        """除开存下来的旧刮削内容 (``test_turn.py`` 里看)."""
        found = (
            path
            for path in self.library.parent.rglob("*")
            if path.is_file() and not (path.suffix == ".nfo" and path.is_relative_to(self.keep))
        )
        return {path.relative_to(self.library.parent).as_posix(): path.read_bytes() for path in found}


@pytest_asyncio.fixture(loop_scope="function")
async def shelf(repo: Repository, tmp_path: Path, resource_store: ResourceStore) -> Shelf:
    library, keep, output = (tmp_path / "disk" / name for name in ("lib", "keep", "out/ABC-123.mp4"))
    old = library / "ABC-123" / "ABC-123.mp4"
    for folder in (old.parent, keep, output.parent):
        folder.mkdir(parents=True)
    old.write_bytes(OLD)
    old.with_suffix(".nfo").write_bytes(b"nfo")
    output.write_bytes(NEW)
    row = await repo.create_library("lib", str(library), write_nfo=False)
    film = await repo.upsert_metadata("ABC-123")
    media = await repo.create_media_file(
        row.id or 0, path=str(old), size=len(OLD), oshash="ff", metadata_id=film.id, duration=60.0
    )
    hot = HotSettings.model_validate({"transcode": {"replaced_folder": str(keep)}})
    return Shelf(repo, library, keep, old, output, media, hot, resource_store)


UNTOUCHED = {"lib/ABC-123/ABC-123.mp4": OLD, "lib/ABC-123/ABC-123.nfo": b"nfo", "out/ABC-123.mp4": NEW}


def _but_saved(shelf: Shelf) -> dict[str, bytes]:
    """除开替换前存到本机的那一份: 换不成时它留着, 下次接着用."""
    return {name: data for name, data in shelf.files().items() if not name.startswith("keep/")}


def _but_trash(shelf: Shelf) -> dict[str, bytes]:
    """除开回收目录: 旧文件已经存到本机, 片库里换下来的那份进回收目录."""
    return {name: data for name, data in shelf.files().items() if TRASH_DIRNAME not in name}


@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
async def test_swaps_and_keeps_the_old_one(shelf: Shelf, suffix: str) -> None:
    shelf.output = shelf.output.rename(shelf.output.with_suffix(suffix))
    job = await shelf.job()
    result = await shelf.replace(job)

    assert result.success and result.result is not None and result.result.replaced == 1
    assert _but_trash(shelf) == {
        f"lib/ABC-123/ABC-123{suffix}": NEW,
        "lib/ABC-123/ABC-123.nfo": b"nfo",
        "keep/ABC-123/ABC-123.mp4": OLD,
        f"out/ABC-123{suffix}": NEW,
    }
    media = await shelf.repo.get_media_file(shelf.media.id or 0)
    assert media is not None and media.metadata_id == shelf.media.metadata_id
    assert (media.path, media.size, media.oshash) == (str(shelf.old.with_suffix(suffix)), len(NEW), None)
    row = await shelf.now(job)
    plan = plan_of(row)
    assert row.replaced_at is not None and plan.swap is None
    assert plan.kept == str(shelf.keep / "ABC-123" / "ABC-123.mp4")

    again = await shelf.replace(job)
    assert again.result is not None and (again.result.replaced, again.result.problems) == (1, [])


async def test_never_overwrites_what_was_kept_before(shelf: Shelf) -> None:
    kept = shelf.keep / "ABC-123" / "ABC-123.mp4"
    kept.parent.mkdir()
    kept.write_bytes(b"earlier")
    await shelf.replace(await shelf.job())
    assert kept.read_bytes() == b"earlier"
    assert (shelf.keep / "ABC-123 (2)" / "ABC-123.mp4").read_bytes() == OLD


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"status": TranscodeStatus.PROBLEM}, "还没有转好"),
        ({"verdict": TranscodeVerdict.WORSE}, "不比片库里现有的好"),
        ({"verdict": TranscodeVerdict.UNKNOWN}, "没能和片库现有的比较"),
        ({"verdict": TranscodeVerdict.ABSENT}, "没能和片库现有的比较"),
        ({"plan": {}}, "片库里的文件变过"),
        ({"plan": {"compare": {"path": "/elsewhere.mp4", "size": 9}}}, "片库里的文件变过"),
        ({"output": None}, "转好的文件不在了"),
        ({"output_size": 5}, "转好的文件不在了"),
        ({"output_sha1": "AB" * 20}, "内容和要换进去的不一样"),
        ({"media_file_id": 999}, "片库里已经没有这个文件"),
        ({"media_file_id": None}, "片库里已经没有这个文件"),
        ({"original_id": 999}, "115 上核实过"),
    ],
)
async def test_refuses(shelf: Shelf, changes: dict[str, object], says: str) -> None:
    job = await shelf.job(**changes)
    result = await shelf.replace(job)
    assert not result.success and result.result is not None
    assert len(result.result.problems) == 1 and says in result.result.problems[0]
    assert _but_saved(shelf) == UNTOUCHED
    assert plan_of(await shelf.now(job)).swap is None


@pytest.mark.parametrize("beat", [True, False])
@pytest.mark.parametrize("verdict", [TranscodeVerdict.WORSE, TranscodeVerdict.UNKNOWN, TranscodeVerdict.ABSENT])
async def test_a_worse_one_goes_in_only_when_beating_the_library_is_off(
    shelf: Shelf, beat: bool, verdict: TranscodeVerdict
) -> None:
    job = await shelf.job(verdict=verdict)
    shelf.hot.transcode.chosen.beat_library = beat  # 转好以后才改开关
    result = await shelf.replace(job)

    assert result.success is (verdict is TranscodeVerdict.WORSE and not beat)
    if not result.success:
        assert shelf.files() == UNTOUCHED
        return
    assert shelf.files()["lib/ABC-123/ABC-123.mp4"] == NEW
    assert (await shelf.replace(job, restore=True)).success
    assert {name: data for name, data in shelf.files().items() if TRASH_DIRNAME not in name} == UNTOUCHED


@pytest.mark.parametrize("status", [Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED])
async def test_a_repacked_original_must_be_verified_first(shelf: Shelf, status: Cloud115OriginalStatus) -> None:
    async with shelf.repo._write_session() as session:
        original = Cloud115Original(
            source_id="1",
            origin="/a.rar",
            path="/a.rar",
            size=1,
            packing="rar",
            version="",
            version_folder="",
            status=status,
        )
        session.add(original)
        await session.commit()
        await session.refresh(original)
    result = await shelf.replace(await shelf.job(original_id=original.id))
    assert result.success is (status is Cloud115OriginalStatus.VERIFIED)


@pytest.mark.parametrize("folder", ["", "nowhere", "lib"])
async def test_needs_a_folder_outside_the_library(shelf: Shelf, folder: str) -> None:
    shelf.hot.transcode.replaced_folder = str(shelf.library.parent / folder) if folder else ""
    result = await shelf.replace(await shelf.job())
    assert not result.success and "放换下来的旧文件的文件夹" in (result.error or "")
    assert shelf.files() == UNTOUCHED


async def test_a_file_in_use_changes_nothing(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(source: Path, dest: Path) -> None:
        raise PermissionError(13, "正被占用", str(source))

    monkeypatch.setattr(fsops, "raw_move", busy)
    result = await shelf.replace(await shelf.job())
    assert not result.success and "正被占用" in (result.result.problems[0] if result.result is not None else "")
    assert _but_saved(shelf) == UNTOUCHED


async def test_puts_the_old_one_back_when_the_database_fails(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: object) -> None:
        raise RuntimeError("db")

    monkeypatch.setattr(replace_module.Replacer, "_update", broken)
    job = await shelf.job()
    result = await shelf.replace(job)
    assert not result.success
    assert {name: data for name, data in _but_saved(shelf).items() if ".amane" not in name} == UNTOUCHED
    row = await shelf.now(job)
    assert row.replaced_at is None and plan_of(row).swap is None


async def test_the_library_record_goes_back_too(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    """文件已经换好、最后一步写库失败: 文件与登记的位置、大小都退回."""
    shelf.output = shelf.output.rename(shelf.output.with_suffix(".mkv"))
    job, before, change = await shelf.job(), await shelf.registered(), shelf.repo.change_transcode_job

    async def broken(job_id: int, **changes: Unpack[TranscodeChanges]) -> TranscodeJob:
        if "replaced_at" in changes:
            raise RuntimeError("db")
        return await change(job_id, **changes)

    monkeypatch.setattr(shelf.repo, "change_transcode_job", broken)
    assert not (await shelf.replace(job)).success
    assert shelf.old.read_bytes() == OLD and not shelf.old.with_suffix(".mkv").exists()
    assert await shelf.registered() == before


def _before_renaming(swap: Swap) -> None:
    Path(swap.fresh).write_bytes(b"half")


def _between_the_renames(swap: Swap) -> None:
    Path(swap.fresh).write_bytes(NEW)
    Path(swap.old).rename(swap.aside)


def _after_renaming(swap: Swap) -> None:
    Path(swap.old).rename(swap.aside)
    Path(swap.final).write_bytes(NEW)


@pytest.mark.parametrize("interrupted", [_before_renaming, _between_the_renames, _after_renaming])
async def test_continues_after_an_interruption(shelf: Shelf, interrupted: Callable[[Swap], None]) -> None:
    old = str(shelf.old)
    kept = str(shelf.keep / "ABC-123" / "ABC-123.mp4")
    swap = Swap(old=old, aside=f"{old}.amane-old", fresh=f"{old}.amane-new", final=old, kept=kept)
    interrupted(swap)
    compared = Compared(path=old, size=len(OLD))
    job = await shelf.job(plan=TranscodePlan(compare=compared, swap=swap).model_dump(mode="json"))
    result = await shelf.replace(job)
    assert result.success, result.result
    assert _but_trash(shelf) == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}


async def test_tries_again_to_move_the_old_file_away(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    real, full = fsops.remove, [True]

    def remove(path: Path, **options: Any) -> Path | None:
        if full[0] and path.name.endswith(".amane-old"):
            raise OSError(28, "硬盘满了")
        return real(path, **options)

    monkeypatch.setattr(fsops, "remove", remove)
    job = await shelf.job()
    result = await shelf.replace(job)
    assert not result.success and result.result is not None and "已经换好" in result.result.problems[0]
    assert shelf.old.read_bytes() == NEW and (await shelf.now(job)).replaced_at is not None
    full[0] = False
    assert (await shelf.replace(job)).success
    assert (shelf.keep / "ABC-123" / "ABC-123.mp4").read_bytes() == OLD


@pytest.mark.parametrize("dropped", [False, True])
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
async def test_puts_the_old_one_back_on_request(shelf: Shelf, suffix: str, dropped: bool) -> None:
    """换回以后与没换过时一样. 输出文件夹里的已经删掉时, 片库里的新文件移到放旧文件的文件夹, 不丢."""
    shelf.output = shelf.output.rename(shelf.output.with_suffix(suffix))
    job, before, untouched = await shelf.job(), await shelf.registered(), shelf.files()
    assert (await shelf.replace(job)).success
    if dropped:
        shelf.output.unlink()
        await shelf.repo.change_transcode_job(job.id or 0, output=None)

    result = await shelf.replace(job, restore=True)

    assert result.success and result.result is not None
    assert (result.result.restore, result.result.replaced) == (True, 1)
    row = await shelf.now(job)
    plan = plan_of(row)
    assert (row.replaced_at, plan.kept, plan.swap) == (None, None, None)
    assert row.output is not None and Path(row.output).read_bytes() == NEW
    assert (Path(row.output) == shelf.output) is not dropped and not Path(row.output).is_relative_to(shelf.library)
    now = {name: data for name, data in shelf.files().items() if TRASH_DIRNAME not in name}
    if dropped:
        del untouched[f"out/ABC-123{suffix}"]
        untouched[Path(row.output).relative_to(shelf.library.parent).as_posix()] = NEW
    assert now == untouched
    path, size, oshash, duration = await shelf.registered()
    assert (path, size, duration) == (before[0], before[1], before[3]) and oshash is None

    assert (await shelf.replace(job)).success, "换回以后还能再换"
    assert shelf.old.with_suffix(suffix).read_bytes() == NEW


async def _library_changed(shelf: Shelf, _job: TranscodeJob) -> None:
    shelf.old.write_bytes(b"edited later")


async def _kept_is_gone(shelf: Shelf, _job: TranscodeJob) -> None:
    (shelf.keep / "ABC-123" / "ABC-123.mp4").unlink()


@pytest.mark.parametrize(
    ("change", "says"),
    [(_library_changed, "片库里的文件又变过"), (_kept_is_gone, "旧文件不在了")],
)
async def test_does_not_put_back_blindly(
    shelf: Shelf, change: Callable[[Shelf, TranscodeJob], Awaitable[None]], says: str
) -> None:
    job = await shelf.job()
    await shelf.replace(job)
    await change(shelf, job)
    before = shelf.files()
    result = await shelf.replace(job, restore=True)
    assert result.result is not None and result.result.replaced == 0
    assert len(result.result.problems) == 1
    assert says in "".join(result.result.problems)
    assert shelf.files() == before and (await shelf.now(job)).replaced_at is not None


class _Outage:
    """第 ``at`` 次读写时网络盘断线: 片库的文件夹读不到. ``late``: 那一次其实做成了, 只是没收到应答."""

    def __init__(self, shelf: Shelf, at: int, *, late: bool, monkeypatch: pytest.MonkeyPatch) -> None:
        self.shelf, self.left, self.late = shelf, at, late
        self.away = shelf.library.with_name("offline")
        for name in ("staged_copy", "raw_move", "staged_move"):
            monkeypatch.setattr(fsops, name, partial(self._run, getattr(fsops, name)))

    def _run(self, real: Callable[..., None], source: Path, dest: Path, **options: object) -> None:
        self.left -= 1
        if self.left != 0:
            real(source, dest, **options)
            return
        if self.late:
            real(source, dest, **options)
        self.shelf.library.rename(self.away)
        raise OSError(59, "网络错误")

    def over(self) -> None:
        self.left = 0
        self.away.rename(self.shelf.library)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("at", [1, 2, 3, 4])
@pytest.mark.parametrize("restore", [False, True])
async def test_survives_an_outage_at_any_step(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, restore: bool, at: int, late: bool
) -> None:
    """断线以后片库原来的文件还在, 连上以后再点一次就做完."""
    job = await shelf.job()
    if restore:
        await shelf.replace(job)
        shelf.output.unlink()
        await shelf.repo.change_transcode_job(job.id or 0, output=None)
    goes, comes = (NEW, OLD) if restore else (OLD, NEW)
    outage = _Outage(shelf, at, late=late, monkeypatch=monkeypatch)

    result = await shelf.replace(job, restore=restore)

    assert not result.success and result.result is not None and len(result.result.problems) == 1
    outage.over()
    assert goes in shelf.files().values(), "换出去的不能丢"
    assert comes in shelf.files().values(), "换进来的不能丢"

    result = await shelf.replace(job, restore=restore)

    assert result.success, result.result
    row = await shelf.now(job)
    assert (row.replaced_at is None) is restore and plan_of(row).swap is None
    assert shelf.old.read_bytes() == comes
    files = {name: data for name, data in shelf.files().items() if TRASH_DIRNAME not in name}
    assert sorted(name for name in files if name.startswith("lib/")) == [
        "lib/ABC-123/ABC-123.mp4",
        "lib/ABC-123/ABC-123.nfo",
    ]
    assert goes in [data for name, data in files.items() if name.startswith("keep/")]


@pytest.mark.parametrize("error", [OSError(28, "硬盘满了"), OSError(59, "网络错误")])
async def test_a_failed_copy_leaves_nothing_behind(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    real = fsops.staged_copy

    def half(source: Path, dest: Path, **options: Any) -> None:
        if not dest.name.endswith(".amane-new"):
            real(source, dest, **options)
            return
        dest.write_bytes(source.read_bytes()[:4])
        raise error

    monkeypatch.setattr(fsops, "staged_copy", half)
    job, before = await shelf.job(), await shelf.registered()
    result = await shelf.replace(job)
    assert not result.success and "复制到片库时出错" in (result.result.problems[0] if result.result is not None else "")
    assert _but_saved(shelf) == UNTOUCHED and await shelf.registered() == before


@pytest.mark.parametrize("copied", [None, b"old", OLD])
async def test_continues_moving_the_old_file_away(shelf: Shelf, copied: bytes | None) -> None:
    """跨盘移走旧文件的途中退出: 复制到一半的重来, 复制完没来得及删的补删."""
    old, kept = str(shelf.old), shelf.keep / "ABC-123" / "ABC-123.mp4"
    aside = shelf.old.rename(f"{old}.amane-old")
    shelf.old.write_bytes(NEW)
    kept.parent.mkdir()
    if copied == OLD:
        kept.write_bytes(copied)
    elif copied is not None:
        fsops.part_path(kept).write_bytes(copied)
    swap = Swap(old=old, aside=str(aside), fresh=f"{old}.amane-new", final=old, kept=str(kept))
    plan = TranscodePlan(compare=Compared(path=old, size=len(OLD)), swap=swap).model_dump(mode="json")
    [job] = [await shelf.job(plan=plan)]
    await shelf.repo.change_transcode_job(job.id or 0, replaced_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert (await shelf.replace(job)).success
    files = {name: data for name, data in shelf.files().items() if TRASH_DIRNAME not in name}
    assert files == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}
    assert plan_of(await shelf.now(job)).kept == str(kept)


async def test_reports_each_one(shelf: Shelf) -> None:
    good, bad = await shelf.job(), await shelf.job(source="/in/2.mkv", verdict=TranscodeVerdict.WORSE)
    handler = TranscodeReplaceHandler(shelf.repo, shelf.hot, resource_store=shelf.store)
    result = await handler.handle(TranscodeReplacePayload(job_ids=[bad.id or 0, good.id or 0, 999, good.id or 0]))
    assert result.success and result.result is not None
    assert (result.result.total, result.result.replaced, len(result.result.problems)) == (3, 1, 2)


# --- 盘没有响应 ---


def _stuck_copy(monkeypatch: pytest.MonkeyPatch, hang: threading.Event, stuck: threading.Event) -> None:
    """复制写下第一块以后不返回."""
    real = fsops.staged_copy

    def copy(source: Path, dest: Path, **options: Any) -> None:
        if not dest.name.endswith(".amane-new"):
            real(source, dest, **options)
            return
        on_chunk = options["on_chunk"]

        def block() -> None:
            stuck.set()
            hang.wait()
            on_chunk()

        options["on_chunk"] = block
        real(source, dest, **options)

    monkeypatch.setattr(fsops, "staged_copy", copy)


def _stuck_rename(monkeypatch: pytest.MonkeyPatch, hang: threading.Event, stuck: threading.Event) -> None:
    """旧文件改了名, 换进来的改名不返回."""
    real = fsops.raw_move

    def move(source: Path, dest: Path) -> None:
        if source.name.endswith(".amane-new"):
            stuck.set()
            hang.wait()
        real(source, dest)

    monkeypatch.setattr(fsops, "raw_move", move)


async def _cancel_once_stuck(shelf: Shelf, job: TranscodeJob, stuck: threading.Event) -> None:
    task = asyncio.create_task(shelf.replace(job))
    assert await asyncio.to_thread(stuck.wait, 10)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 8, "取消 (关闭程序) 不能一直等没有响应的盘"


@pytest.mark.parametrize("make_stuck", [_stuck_copy, _stuck_rename], ids=["复制到一半", "改名做了一半"])
async def test_an_unresponsive_drive_leaves_the_replacement_unfinished(
    shelf: Shelf,
    monkeypatch: pytest.MonkeyPatch,
    hang: threading.Event,
    make_stuck: Callable[[pytest.MonkeyPatch, threading.Event, threading.Event], None],
) -> None:
    monkeypatch.setattr(replace_module, "_LEAVE_S", 0.2)
    stuck = type(hang)()
    make_stuck(monkeypatch, hang, stuck)
    job = await shelf.job()

    await _cancel_once_stuck(shelf, job, stuck)

    row = await shelf.now(job)
    assert row.replaced_at is None and plan_of(row).swap is not None, "记录保持进行中"
    files = shelf.files()
    assert OLD in files.values(), "旧文件完好"
    writing = [name for name in files if ".amane-part" in name or name.endswith(".amane-new")]
    assert writing, "正在写的文件不删"

    again = await shelf.replace(job)
    assert again.result is not None and "还没停下" in again.result.problems[0]
    assert shelf.files() == files

    # 盘恢复, 放下的线程结束; 程序重启后内存里的记录没有了, 中途退出可能留下复制了一半的文件.
    hang.set()
    for _ in range(1000):
        if not shelf.board.busy(shelf.media.id or 0):
            break
        await asyncio.sleep(0.01)
    shelf.board = replace_module.ReplaceBoard()
    monkeypatch.undo()
    if make_stuck is _stuck_copy:
        fsops.part_path(shelf.old.with_name(shelf.old.name + ".amane-new")).write_bytes(b"half")

    result = await shelf.replace(job)

    assert result.success, result.result
    assert _but_trash(shelf) == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}
    row = await shelf.now(job)
    assert row.replaced_at is not None and plan_of(row).swap is None


async def test_an_unanswered_look_replaces_nothing(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    monkeypatch.setattr(detached, "_THERE_S", 0.3)
    stuck_stat(monkeypatch, shelf.old, hang)
    job = await shelf.job()
    result = await shelf.replace(job)
    hang.set()
    assert result.result is not None and "盘没有响应" in result.result.problems[0]
    assert shelf.files() == UNTOUCHED and plan_of(await shelf.now(job)).swap is None


async def test_a_scan_keeps_the_row_of_a_half_replaced_film(shelf: Shelf) -> None:
    """旧文件改了名、新文件没就位时, 扫描按「文件不在」删行会让这件再也接不上."""
    old, media_id = str(shelf.old), shelf.media.id or 0
    kept = str(shelf.keep / "ABC-123" / "ABC-123.mp4")
    swap = Swap(old=old, aside=f"{old}.amane-old", fresh=f"{old}.amane-new", final=old, kept=kept)
    _between_the_renames(swap)
    compared = Compared(path=old, size=len(OLD))
    job = await shelf.job(plan=TranscodePlan(compare=compared, swap=swap).model_dump(mode="json"))
    await shelf.job(source="/in/other.mkv", media_file_id=None)

    assert not await shelf.repo.delete_missing_media_file(media_id, old)

    assert (await shelf.replace(job)).success
    assert shelf.old.read_bytes() == NEW
    shelf.old.unlink()
    assert await shelf.repo.delete_missing_media_file(media_id, old), "换完以后照常清理"


@pytest.mark.parametrize("left", ["file", "record"])
async def test_the_next_replacement_waits_for_the_unfinished_one(shelf: Shelf, left: str) -> None:
    """上一件换出来的还没移走 (或记录还在) 时, 不能把它当成自己改过名的旧文件."""
    old = str(shelf.old)
    if left == "file":
        shelf.old.with_name(shelf.old.name + ".amane-old").write_bytes(b"earliest")
    else:
        kept = str(shelf.keep / "ABC-123" / "ABC-123.mp4")
        swap = Swap(old=old, aside=f"{old}.amane-old", fresh=f"{old}.amane-new", final=old, kept=kept)
        compared = Compared(path=old, size=len(OLD))
        await shelf.job(source="/in/a.mkv", plan=TranscodePlan(compare=compared, swap=swap).model_dump(mode="json"))
    job, before = await shelf.job(), _but_saved(shelf)

    result = await shelf.replace(job)

    assert result.result is not None and result.result.replaced == 0 and result.result.problems
    assert _but_saved(shelf) == before and plan_of(await shelf.now(job)).swap is None


async def test_a_half_copy_that_cannot_be_removed_stays_on_record(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".amane-new") and self.exists():
            raise OSError(59, "网络错误")
        real(self, missing_ok=missing_ok)

    copy = fsops.staged_copy

    def half(source: Path, dest: Path, **options: Any) -> None:
        if not dest.name.endswith(".amane-new"):
            copy(source, dest, **options)
            return
        dest.write_bytes(source.read_bytes()[:4])
        raise OSError(59, "网络错误")

    monkeypatch.setattr(fsops, "staged_copy", half)
    monkeypatch.setattr(Path, "unlink", unlink)
    job = await shelf.job()
    assert not (await shelf.replace(job)).success
    assert plan_of(await shelf.now(job)).swap is not None, "记着, 下次再删"

    monkeypatch.undo()
    assert (await shelf.replace(job)).success
    assert _but_trash(shelf) == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}


async def test_the_record_stays_where_another_task_put_it(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    """退回时登记的已经是别处 (别的任务移走过), 不写回旧位置."""
    elsewhere = str(shelf.library / "moved" / "ABC-123.mp4")

    async def moved_meanwhile(*_: object) -> None:
        await shelf.repo.update_media_file_path(shelf.media.id or 0, elsewhere)
        raise RuntimeError("db")

    monkeypatch.setattr(replace_module.Replacer, "_update", moved_meanwhile)
    assert not (await shelf.replace(await shelf.job())).success
    assert (await shelf.registered())[0] == elsewhere


class _Run:
    """直接用 ``Replacer``, 好看库锁在谁手里."""

    def __init__(self, shelf: Shelf) -> None:
        self.locks = LibraryTaskLocks()
        rule = ReplaceRule.of(shelf.hot.transcode)
        self.replacer = replace_module.Replacer(shelf.repo, self.locks, shelf.keep, rule, board=shelf.board)

    async def lock(self, shelf: Shelf) -> asyncio.Lock:
        return await self.locks.get(shelf.media.library_id)


async def _until(check: Callable[[], bool]) -> None:
    for _ in range(1000):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("没有等到")


@pytest.mark.parametrize("fails", [False, True])
async def test_a_canceled_rename_keeps_the_library_locked(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event, fails: bool
) -> None:
    """取消以后改名还卡着: 库锁到它结束才放. 醒来后失败的照原路退回."""
    monkeypatch.setattr(replace_module, "_LEAVE_S", 0.2)
    stuck, real = type(hang)(), fsops.raw_move

    def move(source: Path, dest: Path) -> None:
        if source.name.endswith(".amane-new"):
            stuck.set()
            hang.wait()
            if fails:
                raise OSError(59, "网络错误")
        real(source, dest)

    monkeypatch.setattr(fsops, "raw_move", move)
    job, run = await shelf.job(), _Run(shelf)
    before = await shelf.registered()
    task = asyncio.create_task(run.replacer.replace(job))
    assert await asyncio.to_thread(stuck.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    lock = await run.lock(shelf)
    assert lock.locked(), "改名没停下之前别的任务不能动这个库"

    hang.set()
    await _until(lambda: not lock.locked())

    row = await shelf.now(job)
    if fails:
        assert shelf.files() == UNTOUCHED and await shelf.registered() == before
        assert row.replaced_at is None and plan_of(row).swap is None
    else:
        assert shelf.old.read_bytes() == NEW and row.replaced_at is not None


@pytest.mark.parametrize("restore", [False, True])
async def test_a_stuck_rename_is_left_to_finish_on_its_own(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event, restore: bool
) -> None:
    job, run = await shelf.job(), _Run(shelf)
    if restore:
        job = await run.replacer.replace(job)
    change = run.replacer.restore if restore else run.replacer.replace
    monkeypatch.setattr(replace_module, "_COMMIT_PATIENCE_S", 0.5)
    _stuck_rename(monkeypatch, hang, type(hang)())

    with pytest.raises(replace_module.CannotReplace, match="后台"):
        await asyncio.wait_for(change(job), 8)

    lock = await run.lock(shelf)
    assert lock.locked()
    other = shelf.library / "DEF-456.mp4"
    other.write_bytes(OLD)
    media = await shelf.repo.create_media_file(shelf.media.library_id, path=str(other), size=len(OLD))
    compared = TranscodePlan(compare=Compared(path=str(other), size=len(OLD))).model_dump(mode="json")
    second = await shelf.job(source="/in/2.mkv", media_file_id=media.id, plan=compared)
    with pytest.raises(replace_module.CannotReplace, match="上一部片"):
        await asyncio.wait_for(run.replacer.replace(second), 8)

    hang.set()
    await _until(lambda: not lock.locked())
    monkeypatch.undo()
    await change(await shelf.now(job))
    row = await shelf.now(job)
    assert (row.replaced_at is None) is restore and plan_of(row).swap is None
    assert shelf.old.read_bytes() == (OLD if restore else NEW)


async def _only_move_left(shelf: Shelf) -> TranscodeJob:
    old = str(shelf.old)
    kept = str(shelf.keep / "ABC-123" / "ABC-123.mp4")
    aside = shelf.old.rename(f"{old}.amane-old")
    shelf.old.write_bytes(NEW)
    swap = Swap(old=old, aside=str(aside), fresh=f"{old}.amane-new", final=old, kept=kept)
    job = await shelf.job(
        plan=TranscodePlan(compare=Compared(path=old, size=len(OLD)), swap=swap).model_dump(mode="json")
    )
    return await shelf.repo.change_transcode_job(job.id or 0, replaced_at=datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize("step", ["copy", "move_away"])
async def test_gives_up_on_a_copy_without_progress(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event, step: str
) -> None:
    monkeypatch.setattr(replace_module, "_COPY_PATIENCE_S", 0.5)
    monkeypatch.setattr(replace_module, "_LEAVE_S", 0.2)

    real = fsops.staged_copy

    def block(*_: object, **__: object) -> None:
        hang.wait()
        raise OSError(59, "网络错误")

    def copy(source: Path, dest: Path, **options: Any) -> None:
        if not dest.name.endswith(".amane-new"):
            real(source, dest, **options)
            return
        block()

    if step == "copy":
        monkeypatch.setattr(fsops, "staged_copy", copy)
        job = await shelf.job()
    else:  # 只差移走旧文件的一件 (本机没有存过, 要跨盘移过去)
        monkeypatch.setattr(fsops, "staged_move", block)
        job = await _only_move_left(shelf)

    result = await asyncio.wait_for(shelf.replace(job), 8)

    assert result.result is not None and "盘没有响应" in result.result.problems[0]
    assert plan_of(await shelf.now(job)).swap is not None, "记录留着"
    assert OLD in shelf.files().values()


class _Checks:
    """代替看进展那一层的钟: 只有读写线程要求时才「过去」一次检查, 机器快慢不影响结果.

    原样用墙钟时, 复制前后那些不报进展的步骤 (开文件、落盘、改名、删源) 在忙的机器上超过耐心就被当成盘没有响应.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.passed = 0
        self._wanted, self._seen = threading.Event(), threading.Event()
        self._waiting = False
        monkeypatch.setattr(detached, "asyncio", SimpleNamespace(**{**vars(asyncio), "wait": self._wait}))

    def let_pass(self, count: int) -> None:
        """(读写线程里) 过去 ``count`` 次检查这么久, 期间不报进展."""
        for _ in range(count):
            self._seen.clear()
            self._wanted.set()
            assert self._seen.wait(LOAD_TOLERANT_TIMEOUT), "没有人来看进展"

    async def _wait(self, works: set[Any], *, timeout: float | None = None) -> tuple[set[Any], set[Any]]:
        if timeout != detached._LOOK_S:  # 别的等待照旧
            return await asyncio.wait(works, timeout=timeout)
        if self._waiting:  # 上一次检查看完了
            self._waiting = False
            self._seen.set()
        while not all(work.done() for work in works):
            if self._wanted.is_set():
                self._wanted.clear()
                self._waiting = True
                self.passed += 1
                return set(), works
            await asyncio.wait(works, timeout=0.01)
        return works, set()


@pytest.mark.parametrize("step", ["copy", "move_away"])
async def test_a_slow_copy_that_progresses_is_not_given_up(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """总时长远超过 ``_COPY_PATIENCE_S``, 但每一块都有进展. 移走旧文件按跨盘复制."""
    monkeypatch.setattr(replace_module, "_COPY_PATIENCE_S", 0.8)
    monkeypatch.setattr(replace_module, "_LEAVE_S", 0.1)  # 超时以后不再等它自己做完
    checks = _Checks(monkeypatch)
    monkeypatch.setattr(fsops, "_COPY_CHUNK", 1)
    real_copy, real_rename = fsops.staged_copy, Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.name.endswith(".amane-old") and Path(target).resolve().is_relative_to(shelf.keep.resolve()):
            raise OSError(errno.EXDEV, "跨盘")
        return real_rename(self, target)

    def copy(source: Path, dest: Path, *, on_chunk: Callable[[], None] | None = None, **options: Any) -> None:
        watched = source.name.endswith(".amane-old") is (step == "move_away")

        def slow() -> None:
            checks.let_pass(3)  # 每块慢到看了三次, 还不到耐心
            assert on_chunk is not None
            on_chunk()

        if watched and on_chunk is None:
            checks.let_pass(9)  # 没有传进度回调的样子: 慢而不报
        real_copy(source, dest, on_chunk=slow if watched and on_chunk is not None else on_chunk, **options)

    job = await (_only_move_left(shelf) if step == "move_away" else shelf.job())
    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(fsops, "staged_copy", copy)
    result = await shelf.replace(job)
    assert result.success, result.result
    assert checks.passed * detached._LOOK_S > 3 * 0.8, "复制的总时长应远超过耐心"
    assert _but_trash(shelf) == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}


async def test_a_silent_keep_drive_is_blamed_by_name(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    """放旧文件的盘没有响应, 不能记到片库的盘上."""
    monkeypatch.setattr(detached, "_THERE_S", 0.3)

    def stuck(*_: object) -> Path:
        hang.wait()
        return shelf.keep

    monkeypatch.setattr(replace_module.Replacer, "_free_kept", stuck)
    with pytest.raises(replace_module.CannotReplace) as refused:
        await _Run(shelf).replacer.replace(await shelf.job())
    assert str(refused.value).endswith(str(shelf.keep))
    assert shelf.files() == UNTOUCHED


@pytest.mark.parametrize("root", [RootState.READABLE, RootState.UNREACHABLE])
async def test_a_record_whose_folder_was_removed_can_be_cleared(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, root: RootState
) -> None:
    """记录留着但还没改名, 用户整理后旧文件夹删掉了. 盘根读不出时不能当成没有."""
    old = str(shelf.old)
    kept = str(shelf.keep / "ABC-123" / "ABC-123.mp4")
    swap = Swap(old=old, aside=f"{old}.amane-old", fresh=f"{old}.amane-new", final=old, kept=kept)
    compared = Compared(path=old, size=len(OLD))
    first = await shelf.job(plan=TranscodePlan(compare=compared, swap=swap).model_dump(mode="json"))
    moved = shelf.library / "sorted" / shelf.old.name
    moved.parent.mkdir()
    shelf.old.rename(moved)
    shutil.rmtree(shelf.old.parent)
    await shelf.repo.update_media_file_path(shelf.media.id or 0, str(moved))
    monkeypatch.setattr(replace_module, "probe_root", lambda _root: root)

    result = await shelf.replace(first)

    assert result.result is not None and result.result.replaced == 0
    if root is RootState.UNREACHABLE:
        assert plan_of(await shelf.now(first)).swap is not None
        return
    assert "片库里的文件变过" in result.result.problems[0]
    assert plan_of(await shelf.now(first)).swap is None
    again = TranscodePlan(compare=Compared(path=str(moved), size=len(OLD))).model_dump(mode="json")
    assert (await shelf.replace(await shelf.job(source="/in/2.mkv", plan=again))).success
    assert moved.read_bytes() == NEW


def _fail_moving(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object, **__: object) -> None:
        raise OSError(28, "硬盘满了")

    monkeypatch.setattr(fsops, "staged_move", full)


@pytest.mark.parametrize("old_spot", ["broken", "empty", "silent", "unchanged", "has_copy"])
async def test_a_new_kept_folder_finishes_the_move(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, hang: threading.Event, old_spot: str
) -> None:
    """存放旧文件的位置不能用了, 用户换了设置. 原位置只是没有响应时照旧: 那边可能有一份."""
    job = await _only_move_left(shelf)
    _fail_moving(monkeypatch)
    assert not (await shelf.replace(job)).success
    monkeypatch.undo()
    was = shelf.keep / "ABC-123" / "ABC-123.mp4"
    now = shelf.keep.with_name("keep2")
    now.mkdir()
    if old_spot != "unchanged":
        shelf.hot.transcode.replaced_folder = str(now)
    if old_spot == "broken":
        monkeypatch.setattr(replace_module, "probe_root", lambda _root: RootState.UNREACHABLE)
        monkeypatch.setattr(replace_module, "_there", lambda path, _root: path.exists())
    elif old_spot == "silent":
        monkeypatch.setattr(detached, "_THERE_S", 0.3)

        def stuck(_kept: Path) -> bool:
            hang.wait()
            return True

        monkeypatch.setattr(replace_module, "_spot_given_up", stuck)
    elif old_spot == "has_copy":
        was.parent.mkdir(exist_ok=True)
        was.write_bytes(OLD)

    result = await shelf.replace(job)

    row = await shelf.now(job)
    expected = now / "ABC-123" / "ABC-123.mp4" if old_spot in ("broken", "empty") else was
    if old_spot == "silent":
        assert not result.success and plan_of(row).swap is not None
        assert shelf.old.with_name(shelf.old.name + ".amane-old").read_bytes() == OLD
        return
    assert result.success, result.result
    assert plan_of(row).kept == str(expected) and expected.read_bytes() == OLD


@pytest.mark.parametrize("edited", [False, True])
async def test_finishes_putting_back_after_the_film_was_moved(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    """换回只差删掉外面那一份时片被整理移走: 按登记的位置核对, 对不上就不删."""
    job = await shelf.job()
    await shelf.replace(job)
    kept = shelf.keep / "ABC-123" / "ABC-123.mp4"

    def later(*_: object) -> None:
        raise OSError(59, "网络错误")

    monkeypatch.setattr(replace_module, "_drop_kept", later)
    assert not (await shelf.replace(job, restore=True)).success
    monkeypatch.undo()
    moved = shelf.library / "sorted" / shelf.old.name
    moved.parent.mkdir()
    shelf.old.rename(moved)
    await shelf.repo.update_media_file_path(shelf.media.id or 0, str(moved))
    if edited:
        moved.write_bytes(b"edited later")

    result = await shelf.replace(job, restore=True)

    assert result.success is not edited, result.result
    assert kept.exists() is edited
    plan = plan_of(await shelf.now(job))
    if not edited:
        assert plan.swap is None and plan.compare is not None and plan.compare.path == str(moved)
