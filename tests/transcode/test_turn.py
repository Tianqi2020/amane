"""替换分步做: 旧的先存好, 换进片库后写内容, 两份核对过才删本机的; 中断后接着做, 只接着做点过替换的."""

# ruff: noqa: F811

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.cloud115.jobs.records import JobFile, JobPlan
from amane.cloud115.versions import Versions
from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.models import TaskType
from amane.db.transcode_models import Archived, SentPack, TurnStage
from amane.handlers import file as companion_file
from amane.media.resource_store import RESOURCE_URL_PREFIX
from amane.transcode.follow import Follower
from amane.transcode.records import Compared, TranscodePlan, plan_of, turn_of
from amane.transcode.replace import Replacer
from amane.transcode.turn import Turner, clear_local, files_digest, sha1_now

from .test_replace import NEW, OLD, shelf  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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


async def _disc(shelf: Shelf, cd: int) -> TranscodeJob:
    """同一文件夹里同一部片的第 ``cd`` 碟."""
    video = shelf.old.with_name(f"ABC-123-CD{cd}.mp4")
    video.write_bytes(OLD)
    media = await shelf.repo.create_media_file(
        shelf.media.library_id, path=str(video), size=len(OLD), metadata_id=shelf.media.metadata_id
    )
    plan = TranscodePlan(compare=Compared(path=str(video), size=len(OLD))).model_dump(mode="json")
    return await shelf.job(match_key="abc-123", source=f"/in/{cd}.mkv", media_file_id=media.id, plan=plan, cd=cd)


async def _archived(shelf: Shelf, job: TranscodeJob, *, digest: str | None = None) -> None:
    """当作旧的已传到 115 (``ARCHIVED``); ``digest`` 不给就是现在 ``files`` 的摘要."""
    turn = turn_of(await shelf.now(job))
    video = next(item for item in turn.files if item.video)
    pack = SentPack(id="1", path="/115/ABC-123.rar", size=1, sha1="0" * 40)
    old = Archived(content=video.sha1, video=pack, extras=pack, digest=digest or files_digest(turn.files))
    assert await shelf.repo.change_transcode_turn(
        job.id or 0, frm=(TurnStage.SAVED,), stage=TurnStage.ARCHIVED, old=old
    )


async def _uploaded(shelf: Shelf, job: TranscodeJob) -> None:
    """当作 owed 的那次传完了: 摘要换成现在的, 清掉 owed."""
    turn = turn_of(await shelf.now(job))
    assert turn.old is not None
    old = turn.old.model_copy(update={"digest": files_digest(turn.files)})
    assert await shelf.repo.change_transcode_turn(job.id or 0, frm=(TurnStage.SWAPPED,), owed=False, old=old)


def _half_written(shelf: Shelf) -> Callable[..., Awaitable[None]]:
    """写了共用的封面就断了."""

    async def half(*_: object, **__: object) -> None:
        (shelf.old.parent / "poster.jpg").write_bytes(b"half written")
        raise OSError("断了")

    return half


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


@pytest.mark.parametrize(
    ("path", "folder"),
    [
        ("/原档/某来源/ABC-123/ABC-123.mp4", "某来源"),
        ("/原档/某来源/ABC-123.mp4", "某来源"),
        ("/JAV 原版/JAV 收藏系列/某系列/原版 - 1080官方/ABC-123.mp4", "原版 - 1080官方"),
        ("/JAV 原版/JAV 收藏系列/某系列/原版 - 1080官方/ABC-123/ABC-123.mp4", "原版 - 1080官方"),
        ("/ABC-123.mp4", ""),
    ],
)
def test_originals_go_under_their_source(path: str, folder: str) -> None:
    assert Versions.from_config(HotSettings().cloud115).source_folder(path, "ABC-123") == folder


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


def _jpeg(color: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (800, 538), color).save(buffer, "JPEG")
    return buffer.getvalue()


XML = "ABC-123-mediainfo.xml"
OLD_CONTENT = {
    "thumb.jpg": _jpeg("red"),
    "fanart.jpg": _jpeg("yellow"),
    "poster.jpg": _jpeg("green"),
    "ABC-123.nfo": b"nfo",
    XML: b"<old/>\n",
}
NEW_IMAGES = {"thumb.jpg": _jpeg("blue"), "fanart.jpg": _jpeg("blue"), "poster.jpg": _jpeg("purple")}


async def _scraped(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    """片库里有旧的图片、NFO、MediaInfo XML; 影片资料换了新的, 新图已经在缓存里. 这个库写 NFO."""
    for name, data in OLD_CONTENT.items():
        (shelf.old.parent / name).write_bytes(data)
    urls: list[str] = []
    for name in ("thumb.jpg", "poster.jpg"):
        record = await shelf.store.import_user_image(NEW_IMAGES[name], filename=name, kind="cover")
        urls.append(f"{RESOURCE_URL_PREFIX}/{shelf.store.url_hash(record.url)}")
    await shelf.repo.upsert_metadata(
        "ABC-123", title="新标题", studio="某厂", thumb_urls=[urls[0]], poster_urls=[urls[1]]
    )
    await shelf.repo.update_library(shelf.media.library_id, write_nfo=True)
    monkeypatch.setattr("amane.handlers.file.mediainfo_xml", lambda _path: "<new/>")


def _content(folder: Path) -> dict[str, bytes]:
    return {name: (folder / name).read_bytes() for name in OLD_CONTENT}


def _assert_new(shelf: Shelf) -> None:
    now = _content(shelf.old.parent)
    assert {name: now[name] for name in NEW_IMAGES} == NEW_IMAGES
    assert "新标题" in now["ABC-123.nfo"].decode("utf-8")
    assert now[XML] == b"<new/>"
    assert shelf.old.read_bytes() == NEW


@pytest.mark.parametrize("cut", [None, "_place_nfo", "_renew_mediainfo"])
async def test_writes_the_new_content_and_keeps_the_old(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, cut: str | None
) -> None:
    """``cut``: 写到这一步断掉, 重跑结果一样."""
    await _scraped(shelf, monkeypatch)
    job = await _job(shelf)
    if cut is not None:

        async def failing(*_: object, **__: object) -> None:
            raise OSError("断了")

        with monkeypatch.context() as broken:
            broken.setattr(f"amane.handlers.file.{cut}", failing)
            await shelf.replace(job)
        assert turn_of(await shelf.now(job)).stage == TurnStage.SWAPPED

    await shelf.replace(job)

    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN
    _assert_new(shelf)
    assert _content(_saved(shelf)) == OLD_CONTENT
    assert not (_saved(shelf) / "_changed").exists()


async def test_restoring_brings_the_old_content_back_and_can_replace_again(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    job = await _job(shelf)
    await shelf.replace(job)
    _assert_new(shelf)

    result = await shelf.replace(job, restore=True)

    assert result.success, result.result
    assert _content(shelf.old.parent) == OLD_CONTENT and shelf.old.read_bytes() == OLD
    assert turn_of(await shelf.now(job)).stage is None

    again = await shelf.replace(job)

    assert again.success, again.result
    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN
    _assert_new(shelf)
    assert _content(_saved(shelf)) == OLD_CONTENT


async def test_goes_on_clearing_after_an_interruption(
    shelf: Shelf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, source = await _confirmed(shelf, tmp_path, apart=True)
    stranger = _saved(shelf) / "stranger.txt"
    stranger.write_bytes(b"not ours")
    local = [_saved(shelf) / "ABC-123.mp4", _saved(shelf) / "ABC-123.nfo", shelf.output, source]
    removed: list[Path] = []

    def one_then_fail(path: Path, size: int) -> None:
        if removed:
            raise OSError("断了")
        removed.append(path)
        path.unlink()

    with monkeypatch.context() as broken:
        broken.setattr("amane.transcode.turn._unlink_sized", one_then_fail)
        await clear_local(shelf.repo, job, shelf.hot)
    turn = turn_of(await shelf.now(job))
    assert turn.stage == TurnStage.CLEARING and turn.problem
    assert sum(path.exists() for path in local) == len(local) - 1

    await clear_local(shelf.repo, await shelf.now(job), shelf.hot)

    row = await shelf.now(job)
    assert turn_of(row).stage == TurnStage.CLEARED and row.output is None
    assert not any(path.exists() for path in local)
    assert stranger.read_bytes() == b"not ours"
    assert _nas(shelf)[VIDEO] == NEW


async def test_two_discs_restored_and_replaced_again_end_up_as_before(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    second = shelf.old.with_name("ABC-123-CD2.mp4")
    second.write_bytes(OLD)
    media = await shelf.repo.create_media_file(
        shelf.media.library_id, path=str(second), size=len(OLD), metadata_id=shelf.media.metadata_id
    )
    plan = TranscodePlan(compare=Compared(path=str(second), size=len(OLD))).model_dump(mode="json")
    before = _nas(shelf)
    first = await _job(shelf)
    other = await shelf.job(match_key="abc-123", source="/in/2.mkv", media_file_id=media.id, plan=plan, cd=2)
    await shelf.replace(first)
    await shelf.replace(other)

    for job, restore in ((first, True), (first, False), (first, True), (other, True)):
        result = await shelf.replace(job, restore=restore)
        assert result.success, result.result

    assert _nas(shelf) == before


async def test_shared_files_stay_when_both_discs_were_saved_first(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    second = shelf.old.with_name("ABC-123-CD2.mp4")
    second.write_bytes(OLD)
    (shelf.old.parent / "trailer.mp4").write_bytes(b"trailer")
    media = await shelf.repo.create_media_file(
        shelf.media.library_id, path=str(second), size=len(OLD), metadata_id=shelf.media.metadata_id
    )
    plan = TranscodePlan(compare=Compared(path=str(second), size=len(OLD))).model_dump(mode="json")
    before = _nas(shelf)
    first = await _job(shelf)
    other = await shelf.job(match_key="abc-123", source="/in/2.mkv", media_file_id=media.id, plan=plan, cd=2)
    for upload in (True, False):  # 两碟都存好了才开始换
        _upload(shelf, upload)
        for job in (first, other):
            result = await shelf.replace(job)
            assert result.success, result.result

    for job in (first, other):
        result = await shelf.replace(job, restore=True)
        assert result.success, result.result

    assert _nas(shelf) == before


async def test_calling_it_off_keeps_the_only_copy(shelf: Shelf) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    lost = shelf.old.with_suffix(".nfo")
    content = lost.read_bytes()
    lost.unlink()

    result = await shelf.replace(job, restore=True)

    assert result.success
    assert (_saved(shelf) / lost.name).read_bytes() == content
    assert not (_saved(shelf) / shelf.old.name).exists()


async def test_a_missing_video_template_field_does_not_block_writing(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    await shelf.repo.upsert_metadata("ABC-123", studio="")
    await shelf.repo.update_library(shelf.media.library_id, video_template="{studio}/{number}.{ext}")
    job = await _job(shelf)

    await shelf.replace(job)

    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN
    _assert_new(shelf)


async def test_without_upload_an_unfinished_turn_blocks_the_next(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    job = await _job(shelf)
    with monkeypatch.context() as broken:
        broken.setattr(Turner, "_write_new", failing)
        await shelf.replace(job)
    again = await shelf.job(match_key="abc-123", source="/in/2.mkv")

    await shelf.replace(again)

    assert turn_of(await shelf.now(again)).stage is None
    assert turn_of(await shelf.now(job)).stage == TurnStage.SWAPPED


async def test_turning_upload_on_after_the_swap_keeps_the_only_original(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    job = await _job(shelf)
    with monkeypatch.context() as broken:
        broken.setattr(Turner, "_write_new", failing)
        await shelf.replace(job)  # 关着「传到 115」换进, 写新内容前断了
    _upload(shelf)
    shelf.old.with_suffix(".nfo").write_bytes(b"edited after the swap")

    await shelf.replace(job)

    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN
    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"nfo"  # 还没传到 115, 本机这份是仅有的
    assert (_saved(shelf) / "_changed" / "ABC-123.nfo").read_bytes() == b"edited after the swap"


async def test_a_disc_is_not_restored_while_the_other_is_half_written(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    other = await _disc(shelf, 2)
    before = _nas(shelf)
    first = await _job(shelf)
    await shelf.replace(first)

    async def failing(*_: object, **__: object) -> None:
        raise OSError("断了")

    with monkeypatch.context() as broken:
        broken.setattr("amane.handlers.file.write_companions", failing)
        await shelf.replace(other)
    half = turn_of(await shelf.now(other))
    assert half.stage == TurnStage.SWAPPED and half.writing

    blocked = await shelf.replace(first, restore=True)

    assert not blocked.success and blocked.result is not None and "ABC-123-CD2.mp4" in blocked.result.problems[0]
    kept = turn_of(await shelf.now(first))
    assert kept.stage == TurnStage.WRITTEN and not kept.back and kept.problem == ""
    for job, restore in ((other, False), (first, True), (other, True)):
        result = await shelf.replace(job, restore=restore)
        assert result.success, result.result
    assert _nas(shelf) == before


async def test_two_discs_left_half_written_are_restored_together(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    await _scraped(shelf, monkeypatch)
    other = await _disc(shelf, 2)
    before = _nas(shelf)
    first = await _job(shelf)
    with monkeypatch.context() as broken:
        broken.setattr("amane.handlers.file.write_companions", _half_written(shelf))
        await shelf.replace(first, other)
    for job in (first, other):
        turn = turn_of(await shelf.now(job))
        assert turn.stage == TurnStage.SWAPPED and turn.writing
    cover = next(item for item in turn_of(await shelf.now(other)).files if item.name == "poster.jpg")
    assert Path(cover.path).read_bytes() == b"half written"
    cut = turn_of(await shelf.now(first)).problem  # 写断时记下的

    blocked = await shelf.replace(first, restore=True)

    assert not blocked.success and blocked.result is not None and "ABC-123-CD2.mp4" in blocked.result.problems[0]
    kept = turn_of(await shelf.now(first))
    assert (kept.problem, kept.back, kept.stage) == (cut, False, TurnStage.SWAPPED)  # 被挡不记问题

    result = await shelf.replace(first, other, restore=True)

    assert result.success, result.result
    for job in (first, other):
        assert turn_of(await shelf.now(job)).stage is None
    assert _nas(shelf) == before


async def test_a_later_disc_that_saved_half_written_files_is_restored_first(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    other = await _disc(shelf, 2)
    before = _nas(shelf)
    first = await _job(shelf)
    real = companion_file.write_companions
    calls: list[int] = []

    async def cut_once(*args: object, **kwargs: object) -> str | None:
        calls.append(1)
        if len(calls) == 1:
            (shelf.old.parent / "poster.jpg").write_bytes(b"half written")
            raise OSError("断了")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as broken:
        broken.setattr("amane.handlers.file.write_companions", cut_once)
        for job in (first, other, first):  # 写到一半, 第二碟存下写了一半的封面并写完, 第一碟接着写完
            await shelf.replace(job)
    for job in (first, other):
        assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN

    blocked = await shelf.replace(first, restore=True)

    assert not blocked.success and blocked.result is not None and "ABC-123-CD2.mp4" in blocked.result.problems[0]
    assert turn_of(await shelf.now(first)).problem == ""
    for job in (other, first):
        result = await shelf.replace(job, restore=True)
        assert result.success, result.result
    assert _nas(shelf) == before


async def test_three_discs_left_half_written_are_restored_together(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    other = await _disc(shelf, 2)
    third = await _disc(shelf, 3)
    before = _nas(shelf)
    first = await _job(shelf)
    jobs = (first, other, third)
    with monkeypatch.context() as broken:
        broken.setattr("amane.handlers.file.write_companions", _half_written(shelf))
        await shelf.replace(*jobs)
    for job in jobs:
        turn = turn_of(await shelf.now(job))
        assert turn.stage == TurnStage.SWAPPED and turn.writing

    result = await shelf.replace(*jobs, restore=True)

    assert result.success, result.result
    for job in jobs:
        assert turn_of(await shelf.now(job)).stage is None
    assert _nas(shelf) == before


async def test_restoring_checks_the_other_disc_again_under_the_lock(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scraped(shelf, monkeypatch)
    other = await _disc(shelf, 2)
    before = _nas(shelf)
    first = await _job(shelf)
    await shelf.replace(first)

    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    with monkeypatch.context() as broken:
        broken.setattr(Turner, "_write_new", failing)
        await shelf.replace(other)
    waiting = turn_of(await shelf.now(other))
    assert waiting.stage == TurnStage.SWAPPED and not waiting.writing

    real = Replacer.restore

    async def starting(self: Replacer, job: TranscodeJob) -> TranscodeJob:
        result = await real(self, job)
        # 别的任务这时开始写第二碟
        assert await shelf.repo.change_transcode_turn(other.id or 0, frm=(TurnStage.SWAPPED,), writing=True)
        return result

    with monkeypatch.context() as broken:
        broken.setattr(Replacer, "restore", starting)
        stopped = await shelf.replace(first, restore=True)

    assert not stopped.success
    turn = turn_of(await shelf.now(first))
    assert turn.back and "ABC-123-CD2.mp4" in turn.problem
    assert _content(_saved(shelf)) == OLD_CONTENT  # 本机存的一个没删
    assert (shelf.old.parent / "poster.jpg").read_bytes() == NEW_IMAGES["poster.jpg"]  # 还没放回
    for job in (other, first):
        result = await shelf.replace(job, restore=True)
        assert result.success, result.result
    assert _nas(shelf) == before


async def _swap_without_writing(shelf: Shelf, monkeypatch: pytest.MonkeyPatch, job: TranscodeJob) -> None:
    """换进片库, 还没写新内容."""

    async def failing(_self: Turner, _job: TranscodeJob) -> str:
        raise OSError("断了")

    with monkeypatch.context() as broken:
        broken.setattr(Turner, "_write_new", failing)
        await shelf.replace(job)
    assert turn_of(await shelf.now(job)).stage == TurnStage.SWAPPED


async def test_a_sent_file_changed_after_the_swap_is_updated_in_place(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    await _archived(shelf, job)
    await _swap_without_writing(shelf, monkeypatch, job)
    nfo = shelf.old.with_suffix(".nfo")
    nfo.write_bytes(b"edited after the swap")

    await shelf.replace(job)

    turn = turn_of(await shelf.now(job))
    assert (turn.stage, turn.owed, turn.writing) == (TurnStage.SWAPPED, True, False)
    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"edited after the swap"
    assert not (_saved(shelf) / "_changed").exists()
    assert nfo.read_bytes() == b"edited after the swap"

    await _uploaded(shelf, job)
    await shelf.replace(job)
    assert turn_of(await shelf.now(job)).stage == TurnStage.WRITTEN


async def test_a_sent_file_changed_with_upload_off_is_updated_and_written(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    await _archived(shelf, job)
    _upload(shelf, False)
    await _swap_without_writing(shelf, monkeypatch, job)
    shelf.old.with_suffix(".nfo").write_bytes(b"edited after the swap")

    await shelf.replace(job)

    turn = turn_of(await shelf.now(job))
    assert turn.stage == TurnStage.WRITTEN and not turn.owed
    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"edited after the swap"
    assert not (_saved(shelf) / "_changed").exists()
    assert turn.old is not None and turn.old.digest != files_digest(turn.files)  # 打开上传会重传内容包


async def test_changing_again_does_not_touch_the_previous_copy(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    _upload(shelf)
    job = await _job(shelf)
    await shelf.replace(job)
    await _archived(shelf, job, digest="stale")  # 上一轮存到一半中断, 摘要对不上
    await _swap_without_writing(shelf, monkeypatch, job)
    nfo = shelf.old.with_suffix(".nfo")
    nfo.write_bytes(b"edited once")
    await shelf.replace(job)
    assert turn_of(await shelf.now(job)).owed
    await _uploaded(shelf, job)
    nfo.write_bytes(b"edited a second time")

    await shelf.replace(job)

    assert (_saved(shelf) / "ABC-123.nfo").read_bytes() == b"nfo"
    assert (_saved(shelf) / "_changed" / "ABC-123.nfo").read_bytes() == b"edited a second time"
    files = turn_of(await shelf.now(job)).files
    for item in files:
        local = Path(item.path)
        assert (local.stat().st_size, sha1_now(local)) == (item.size, item.sha1), item.name
    assert {path for path in _saved(shelf).rglob("*") if path.is_file()} == {Path(item.path) for item in files}
