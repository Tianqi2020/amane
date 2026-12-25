"""换掉片库里的旧文件与换回去: 成功时各文件在哪, 不该换的不换, 失败时退回, 断线与中断后接着做."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Unpack

import pytest
import pytest_asyncio

from amane.concurrency import detached
from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Original, Cloud115OriginalStatus
from amane.db.repos import HoldEntry
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeStatus, TranscodeStep, TranscodeVerdict
from amane.handlers import TranscodeReplaceHandler, TranscodeReplacePayload
from amane.library import fsops
from amane.library.rules import TRASH_DIRNAME
from amane.transcode import replace as replace_module
from amane.transcode.records import Compared, Swap, TranscodePlan, plan_of

from .conftest import stuck_stat

if TYPE_CHECKING:
    import threading
    from collections.abc import Awaitable, Callable

    from amane.db.models import MediaFile
    from amane.db.repos.transcode import TranscodeChanges
    from amane.db.repository import Repository
    from amane.handlers import TaskResult, TranscodeReplaceResult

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
    job_ids: list[int] = field(default_factory=list)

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
        handler = TranscodeReplaceHandler(self.repo, self.hot)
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
        found = (path for path in self.library.parent.rglob("*") if path.is_file())
        return {path.relative_to(self.library.parent).as_posix(): path.read_bytes() for path in found}


@pytest_asyncio.fixture(loop_scope="function")
async def shelf(repo: Repository, tmp_path: Path) -> Shelf:
    library, keep, output = (tmp_path / "disk" / name for name in ("lib", "keep", "out/ABC-123.mp4"))
    old = library / "ABC-123" / "ABC-123.mp4"
    for folder in (old.parent, keep, output.parent):
        folder.mkdir(parents=True)
    old.write_bytes(OLD)
    old.with_suffix(".nfo").write_bytes(b"nfo")
    output.write_bytes(NEW)
    row = await repo.create_library("lib", str(library))
    film = await repo.upsert_metadata("ABC-123")
    media = await repo.create_media_file(
        row.id or 0, path=str(old), size=len(OLD), oshash="ff", metadata_id=film.id, duration=60.0
    )
    hot = HotSettings.model_validate({"transcode": {"replaced_folder": str(keep)}})
    return Shelf(repo, library, keep, old, output, media, hot)


UNTOUCHED = {"lib/ABC-123/ABC-123.mp4": OLD, "lib/ABC-123/ABC-123.nfo": b"nfo", "out/ABC-123.mp4": NEW}


@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
async def test_swaps_and_keeps_the_old_one(shelf: Shelf, suffix: str) -> None:
    shelf.output = shelf.output.rename(shelf.output.with_suffix(suffix))
    job = await shelf.job()
    result = await shelf.replace(job)

    assert result.success and result.result is not None and result.result.replaced == 1
    assert shelf.files() == {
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
    assert kept.with_name("ABC-123 (2).mp4").read_bytes() == OLD


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"status": TranscodeStatus.PROBLEM}, "还没有转好"),
        ({"verdict": TranscodeVerdict.WORSE}, "不比片库里现有的好"),
        ({"verdict": TranscodeVerdict.UNKNOWN}, "不比片库里现有的好"),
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
    assert shelf.files() == UNTOUCHED
    assert plan_of(await shelf.now(job)).swap is None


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


async def test_held_films_are_not_replaced(shelf: Shelf) -> None:
    await shelf.repo.add_processing_holds([HoldEntry("ABC-123")])
    result = await shelf.replace(await shelf.job())
    assert result.result is not None and (result.result.held, result.result.replaced) == (1, 0)
    assert shelf.files() == UNTOUCHED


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
    assert shelf.files() == UNTOUCHED


async def test_puts_the_old_one_back_when_the_database_fails(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: object) -> None:
        raise RuntimeError("db")

    monkeypatch.setattr(replace_module.Replacer, "_update", broken)
    job = await shelf.job()
    result = await shelf.replace(job)
    assert not result.success
    assert {name: data for name, data in shelf.files().items() if ".amane" not in name} == UNTOUCHED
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
    assert shelf.files() == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}


async def test_tries_again_to_move_the_old_file_away(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    real, full = fsops.staged_move, [True]

    def move(source: Path, dest: Path) -> None:
        if full[0]:
            raise OSError(28, "硬盘满了")
        real(source, dest)

    monkeypatch.setattr(fsops, "staged_move", move)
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


async def _held(shelf: Shelf, _job: TranscodeJob) -> None:
    await shelf.repo.add_processing_holds([HoldEntry("ABC-123")])


@pytest.mark.parametrize(
    ("change", "says"),
    [(_library_changed, "片库里的文件又变过"), (_kept_is_gone, "旧文件不在了"), (_held, "")],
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
    assert (result.result.held, len(result.result.problems)) == ((1, 0) if not says else (0, 1))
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
            return real(source, dest, **options)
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
    def half(source: Path, dest: Path, **_: object) -> None:
        dest.write_bytes(source.read_bytes()[:4])
        raise error

    monkeypatch.setattr(fsops, "staged_copy", half)
    job, before = await shelf.job(), await shelf.registered()
    result = await shelf.replace(job)
    assert not result.success and "复制到片库时出错" in (result.result.problems[0] if result.result is not None else "")
    assert shelf.files() == UNTOUCHED and await shelf.registered() == before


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
    handler = TranscodeReplaceHandler(shelf.repo, shelf.hot)
    result = await handler.handle(TranscodeReplacePayload(job_ids=[bad.id or 0, good.id or 0, 999, good.id or 0]))
    assert result.success and result.result is not None
    assert (result.result.total, result.result.replaced, len(result.result.problems)) == (3, 1, 2)


# --- 盘没有响应 ---


def _stuck_copy(monkeypatch: pytest.MonkeyPatch, hang: threading.Event, stuck: threading.Event) -> None:
    """复制写下第一块以后不返回."""
    real = fsops.staged_copy

    def copy(source: Path, dest: Path, *, on_chunk: Callable[[], None]) -> None:
        def block() -> None:
            stuck.set()
            hang.wait()
            on_chunk()

        real(source, dest, on_chunk=block)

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
        if not replace_module._busy(shelf.media.id or 0):
            break
        await asyncio.sleep(0.01)
    replace_module._RUNNING.clear()
    monkeypatch.undo()
    if make_stuck is _stuck_copy:
        fsops.part_path(shelf.old.with_name(shelf.old.name + ".amane-new")).write_bytes(b"half")

    result = await shelf.replace(job)

    assert result.success, result.result
    assert shelf.files() == UNTOUCHED | {"lib/ABC-123/ABC-123.mp4": NEW, "keep/ABC-123/ABC-123.mp4": OLD}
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
