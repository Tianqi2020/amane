"""替换分步做: 旧的先存好, 换进片库后写内容, 两份核对过才删本机的; 中断后接着做, 只接着做点过替换的."""

# ruff: noqa: F811

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.jobs.records import JobFile, JobPlan
from amane.cloud115.versions import Versions
from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.models import TaskType
from amane.db.transcode_models import TurnStage
from amane.transcode.follow import Follower
from amane.transcode.records import Compared, TranscodePlan, plan_of, turn_of
from amane.transcode.turn import Turner, clear_local

from .test_replace import NEW, OLD, shelf  # noqa: F401

if TYPE_CHECKING:
    from amane.db.transcode_models import TranscodeJob

    from .test_replace import Shelf

pytestmark = pytest.mark.asyncio(loop_scope="function")

VIDEO = "lib/ABC-123/ABC-123.mp4"
NFO = "lib/ABC-123/ABC-123.nfo"


def _saved(shelf: Shelf) -> Path:
    return shelf.keep / "ABC-123"


def _upload(shelf: Shelf, on: bool = True) -> None:
    shelf.hot.transcode.upload_replaced = on


async def _job(shelf: Shelf) -> TranscodeJob:
    return await shelf.job(match_key="abc-123")


def _nas(shelf: Shelf) -> dict[str, bytes]:
    return {name: data for name, data in shelf.files().items() if name.startswith("lib/") and "amane" not in name}


async def test_saves_video_and_companions_before_anything_changes(shelf: Shelf) -> None:
    _upload(shelf)
    (shelf.old.parent / "extrafanart").mkdir()
    (shelf.old.parent / "extrafanart" / "1.jpg").write_bytes(b"still")
    before = _nas(shelf)
    job = await _job(shelf)

    result = await shelf.replace(job)

    assert result.success and result.result is not None and result.result.saved == 1
    assert _nas(shelf) == before  # 传到 115 以前片库里一样都不动
    row = await shelf.now(job)
    turn = turn_of(row)
    assert turn.stage == TurnStage.SAVED and row.replaced_at is None
    assert {item.name for item in turn.files} == {"ABC-123.mp4", "ABC-123.nfo", "extrafanart/1.jpg"}
    assert (_saved(shelf) / "ABC-123.mp4").read_bytes() == OLD
    assert (_saved(shelf) / "extrafanart" / "1.jpg").read_bytes() == b"still"
    assert plan_of(row).kept == str(_saved(shelf) / "ABC-123.mp4")


async def test_an_interrupted_save_does_not_copy_again(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    _upload(shelf)
    job = await _job(shelf)
    copied: list[str] = []
    real = Turner._copy

    async def failing(self: Turner, film: int, source: Path, local: Path) -> str:
        if copied:
            raise OSError("断了")
        copied.append(source.name)
        return await real(self, film, source, local)

    monkeypatch.setattr(Turner, "_copy", failing)
    await shelf.replace(job)
    turn = turn_of(await shelf.now(job))
    assert turn.stage == TurnStage.SAVING and turn.problem and len(turn.files) == 1
    assert _nas(shelf) == {VIDEO: OLD, NFO: b"nfo"}

    async def counting(self: Turner, film: int, source: Path, local: Path) -> str:
        copied.append(source.name)
        return await real(self, film, source, local)

    monkeypatch.setattr(Turner, "_copy", counting)
    await shelf.replace(job)
    assert turn_of(await shelf.now(job)).stage == TurnStage.SAVED
    assert sorted(copied) == ["ABC-123.mp4", "ABC-123.nfo"]


async def test_saves_again_when_the_library_changed(shelf: Shelf) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    shelf.old.with_suffix(".nfo").write_bytes(b"edited nfo")
    assert await shelf.repo.change_transcode_turn(job.id or 0, frm=(TurnStage.SAVED,), stage=TurnStage.ARCHIVED)

    result = await shelf.replace(job)

    assert result.result is not None and result.result.saved == 1
    assert _nas(shelf) == {VIDEO: OLD, NFO: b"edited nfo"}  # 没有覆盖没存过的
    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"edited nfo"


async def test_continues_to_write_after_the_swap(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await _job(shelf)
    real = Turner._write_new

    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    monkeypatch.setattr(Turner, "_write_new", failing)
    await shelf.replace(job)
    assert turn_of(await shelf.now(job)).stage == TurnStage.SWAPPED
    assert _nas(shelf)[VIDEO] == NEW

    monkeypatch.setattr(Turner, "_write_new", real)
    await shelf.replace(job)
    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN


async def test_restores_video_and_companions(shelf: Shelf) -> None:
    job = await _job(shelf)
    await shelf.replace(job)
    shelf.old.with_suffix(".nfo").write_bytes(b"new nfo")

    result = await shelf.replace(job, restore=True)

    assert result.success
    assert _nas(shelf) == {VIDEO: OLD, NFO: b"nfo"}
    turn = turn_of(await shelf.now(job))
    assert (turn.stage, turn.back, turn.files) == (None, False, [])
    assert not (_saved(shelf) / "ABC-123.nfo").exists()


async def test_a_full_plan_write_keeps_the_turn(shelf: Shelf) -> None:
    job = await _job(shelf)
    await shelf.replace(job)
    stale = TranscodePlan().model_dump(mode="json")

    row = await shelf.repo.change_transcode_job(job.id or 0, plan=stale)

    assert turn_of(row).stage == TurnStage.WRITTEN


async def test_restoring_and_clearing_cannot_both_start(shelf: Shelf) -> None:
    job = await _job(shelf)
    await shelf.replace(job)
    job_id = job.id or 0
    repo = shelf.repo
    assert await repo.change_transcode_turn(job_id, frm=(TurnStage.WRITTEN,), stage=TurnStage.CONFIRMED)
    assert await repo.change_transcode_turn(job_id, frm=(TurnStage.CONFIRMED,), back=True)
    cleared = await repo.change_transcode_turn(
        job_id, frm=(TurnStage.CONFIRMED,), only_back=False, stage=TurnStage.CLEARING
    )
    assert cleared is None


async def _confirmed(shelf: Shelf, tmp_path: Path, *, apart: bool) -> tuple[TranscodeJob, Path]:
    """换好、写好、当作 115 上核对过了的一件. ``apart``: 原视频在为转码取回的文件夹里."""
    root = tmp_path / "disk" / "originals"
    source = (root if apart else tmp_path / "disk" / "other") / "某来源" / "ABC-123" / "ABC-123.mkv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    shelf.hot.transcode.source_folder = str(root)
    job = await shelf.job(match_key="abc-123", source=str(source), source_size=6)
    await shelf.replace(job)
    row = await shelf.repo.change_transcode_turn(job.id or 0, frm=(TurnStage.WRITTEN,), stage=TurnStage.CONFIRMED)
    assert row is not None
    return row, source


@pytest.mark.parametrize("apart", [True, False])
async def test_clears_only_what_it_recorded(shelf: Shelf, tmp_path: Path, apart: bool) -> None:
    job, source = await _confirmed(shelf, tmp_path, apart=apart)
    stranger = _saved(shelf) / "stranger.txt"
    stranger.write_bytes(b"not ours")

    await clear_local(shelf.repo, job, shelf.hot)

    row = await shelf.now(job)
    assert turn_of(row).stage == TurnStage.CLEARED and row.output is None
    assert stranger.read_bytes() == b"not ours"
    assert not (_saved(shelf) / "ABC-123.mp4").exists()
    assert not shelf.output.exists()
    assert source.exists() is not apart  # 不在为转码取回的文件夹里的不删
    assert _nas(shelf)[VIDEO] == NEW


async def test_deletes_nothing_when_the_new_file_is_wrong(shelf: Shelf, tmp_path: Path) -> None:
    job, source = await _confirmed(shelf, tmp_path, apart=True)
    shelf.old.write_bytes(b"x" * len(NEW))

    await clear_local(shelf.repo, job, shelf.hot)

    turn = turn_of(await shelf.now(job))
    assert turn.stage == TurnStage.CONFIRMED and turn.problem
    assert source.exists() and shelf.output.exists() and (_saved(shelf) / "ABC-123.mp4").exists()


async def test_follows_only_what_the_user_asked_for(shelf: Shelf) -> None:
    _upload(shelf)
    follower = Follower(shelf.repo, lambda: shelf.hot)
    job = await _job(shelf)

    await follower.step()
    assert turn_of(await shelf.now(job)).task_id is None  # 没点过替换

    await shelf.replace(job)
    await follower.step()
    assert turn_of(await shelf.now(job)).task_id is None  # 等传输

    await shelf.repo.change_transcode_turn(job.id or 0, frm=(TurnStage.SAVED,), stage=TurnStage.ARCHIVED)
    await follower.step()
    task_id = turn_of(await shelf.now(job)).task_id
    assert task_id is not None
    task = await shelf.repo.get_task(task_id)
    assert task is not None and task.type == TaskType.TRANSCODE_REPLACE
    await follower.step()
    assert turn_of(await shelf.now(job)).task_id == task_id  # 还排着不重复提交


def test_originals_go_under_their_source() -> None:
    versions = Versions.from_config(HotSettings().cloud115)
    assert versions.source_folder("/原档/某来源/ABC-123/ABC-123.mp4", "ABC-123") == "某来源"
    assert versions.source_folder("/原档/某来源/ABC-123.mp4", "ABC-123") == "某来源"
    assert versions.source_folder("/ABC-123.mp4", "ABC-123") == ""


async def test_calling_it_off_leaves_the_library_alone(shelf: Shelf) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    before = _nas(shelf)

    result = await shelf.replace(job, restore=True)

    assert result.success
    assert _nas(shelf) == before
    row = await shelf.now(job)
    assert (turn_of(row).stage, turn_of(row).back, plan_of(row).kept) == (None, False, None)
    assert not (_saved(shelf) / "ABC-123.mp4").exists()
    again = await shelf.replace(job)
    assert again.result is not None and again.result.saved == 1


async def test_saves_what_changed_before_writing_over_it(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await _job(shelf)
    real = Turner._write_new

    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    monkeypatch.setattr(Turner, "_write_new", failing)
    await shelf.replace(job)
    monkeypatch.setattr(Turner, "_write_new", real)
    shelf.old.with_suffix(".nfo").write_bytes(b"edited after the swap")

    await shelf.replace(job)

    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN
    assert (_saved(shelf) / "_changed" / "ABC-123.nfo").read_bytes() == b"edited after the swap"
    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"nfo"


async def test_the_second_disc_does_not_save_what_the_first_wrote(shelf: Shelf) -> None:
    second = shelf.old.with_name("ABC-123-CD2.mp4")
    second.write_bytes(OLD)
    media = await shelf.repo.create_media_file(
        shelf.media.library_id, path=str(second), size=len(OLD), metadata_id=shelf.media.metadata_id
    )
    plan = TranscodePlan(compare=Compared(path=str(second), size=len(OLD))).model_dump(mode="json")
    first = await _job(shelf)
    await shelf.replace(first)
    other = await shelf.job(match_key="abc-123", source="/in/2.mkv", media_file_id=media.id, plan=plan, cd=2)

    await shelf.replace(other)

    names = {item.name for item in turn_of(await shelf.now(other)).files}
    assert names == {"ABC-123-CD2.mp4"}


@pytest.mark.parametrize("checked", [True, False])
async def test_side_files_go_only_with_a_checked_record(shelf: Shelf, tmp_path: Path, checked: bool) -> None:
    job, source = await _confirmed(shelf, tmp_path, apart=True)
    subtitle = source.with_suffix(".srt")
    subtitle.write_bytes(b"sub")
    files = [JobFile(name=p.name, size=p.stat().st_size, local_path=str(p)) for p in (source, subtitle)]
    record = await shelf.repo.cloud115_add_job(
        Cloud115Job(
            kind=Cloud115JobKind.FETCH,
            number="ABC-123",
            match_key="abc-123",
            status=Cloud115JobStatus.DONE,
            plan=JobPlan(files=files).model_dump(mode="json"),
        )
    )
    verified = [record.id or 0] if checked else []
    assert await shelf.repo.change_transcode_turn(job.id or 0, frm=None, verified=verified)

    await clear_local(shelf.repo, await shelf.now(job), shelf.hot)

    assert not source.exists()
    assert subtitle.exists() is not checked
