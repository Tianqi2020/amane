"""换掉片库里的旧文件: 成功时各文件在哪, 不该换的不换, 失败时退回, 中断后接着做."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Original, Cloud115OriginalStatus
from amane.db.repos import HoldEntry
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeStatus, TranscodeStep, TranscodeVerdict
from amane.handlers import TranscodeReplaceHandler, TranscodeReplacePayload
from amane.library import fsops
from amane.transcode import replace as replace_module
from amane.transcode.records import Compared, Swap, TranscodePlan, plan_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.db.models import MediaFile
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

    async def replace(self, *jobs: TranscodeJob) -> TaskResult[TranscodeReplaceResult]:
        handler = TranscodeReplaceHandler(self.repo, self.hot)
        return await handler.handle(TranscodeReplacePayload(job_ids=[job.id or 0 for job in jobs]))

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
        ({"output_sha1": "AB" * 20}, "内容和转好的不一样"),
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
    assert not result.success and result.result is not None and "已经换成新的" in result.result.problems[0]
    assert shelf.old.read_bytes() == NEW and (await shelf.now(job)).replaced_at is not None
    full[0] = False
    assert (await shelf.replace(job)).success
    assert (shelf.keep / "ABC-123" / "ABC-123.mp4").read_bytes() == OLD


async def test_reports_each_one(shelf: Shelf) -> None:
    good, bad = await shelf.job(), await shelf.job(source="/in/2.mkv", verdict=TranscodeVerdict.WORSE)
    handler = TranscodeReplaceHandler(shelf.repo, shelf.hot)
    result = await handler.handle(TranscodeReplacePayload(job_ids=[bad.id or 0, good.id or 0, 999, good.id or 0]))
    assert result.success and result.result is not None
    assert (result.result.total, result.result.replaced, len(result.result.problems)) == (3, 1, 2)
