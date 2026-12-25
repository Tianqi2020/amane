"""用真的 ffmpeg 走完整个流程 (编码器用 x265 代替显卡的). 本机没有合适的 ffmpeg 时跳过."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config.manager import TranscodeConfig
from amane.db.repos import HoldEntry
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeProblem, TranscodeStep
from amane.transcode.probe import read_facts
from amane.transcode.records import MARK, NotWorthIt, TranscodeTrouble, TranscodeWaits, plan_of
from amane.transcode.runner import Source, Transcoder

from .conftest import x265

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.transcode.encoder import Tools

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _transcoder(repo: Repository, tools: Tools, tmp_path: Path, kind: type[Transcoder] = Transcoder) -> Transcoder:
    output = tmp_path / "out"
    output.mkdir(exist_ok=True)
    return kind(
        repo=repo,
        tools=tools,
        # 画质目标写明, 不随默认值变: 这里的片段只有 0.4 秒, 开头的关键帧占得多, 试转的分数比整部偏高.
        config=TranscodeConfig(hardware_decode=False, score_threads=2, max_loss=3, max_loss_worst=6),
        output=output,
        work=output / "amane-transcode" / "1",
        encoder=x265,
        window_s=0.4,
        chunk_frames=lambda _facts: 150,
    )


async def _job(repo: Repository, path: Path, number: str | None = "ABC-123") -> TranscodeJob:
    stat = path.stat()
    job = TranscodeJob(
        origin=TranscodeOrigin.PICKED,
        number=number,
        source=str(path),
        source_size=stat.st_size,
        source_mtime_ns=stat.st_mtime_ns,
    )
    return (await repo.add_transcode_jobs([job]))[0]


async def test_transcodes_checks_and_places(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    source = tmp_path / "in" / film.name
    source.parent.mkdir()
    shutil.copy2(film, source)
    source.with_suffix(".zh.srt").write_text("字幕", "utf-8")
    before = source.read_bytes()

    job = await _transcoder(repo, tools, tmp_path).run(await _job(repo, source))

    assert job.step == TranscodeStep.PLACED
    output = tmp_path / "out" / "ABC-123" / "ABC-123.mp4"
    assert job.output == str(output)
    assert output.with_suffix(".zh.srt").read_text("utf-8") == "字幕"
    assert source.read_bytes() == before
    old, new = await asyncio.gather(read_facts(tools.ffprobe, source), read_facts(tools.ffprobe, output))
    assert new.video.codec == "hevc" and new.size < old.size
    assert (new.audio, new.subtitles, new.chapters) == (old.audio, old.subtitles, old.chapters)
    assert job.source_sha1 is not None and MARK in new.comment and job.source_sha1 in new.comment
    plan = plan_of(job)
    assert len(plan.chunks) == 3 and sum(chunk.count for chunk in plan.chunks) == plan.frames
    assert plan.scores and all(abs(a - b) < 3 for a, b in zip(plan.scores, plan.expected, strict=True))


async def test_resumes_where_it_stopped(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    """编到一半取消, 下次只编剩下的."""
    first = _transcoder(repo, tools, tmp_path)
    job = await _job(repo, film)
    task = asyncio.create_task(first.run(job))
    while True:
        await asyncio.sleep(0.05)
        row = await repo.transcode_job(job.id or 0)
        assert row is not None and not task.done()
        if plan_of(row).chunks:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    kept = plan_of(row).chunks[0]
    chunk = first.work / f"{kept.first:09d}.chunk"
    written = chunk.stat().st_mtime_ns

    done = await _transcoder(repo, tools, tmp_path).run(row)

    assert done.step == TranscodeStep.PLACED
    assert chunk.stat().st_mtime_ns == written, "做完的那一段又编了一次"
    assert len(plan_of(done).trials) == len(plan_of(row).trials)


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (["-c", "copy", "-metadata", f"comment={MARK} source-sha1=X"], TranscodeProblem.ALREADY_TRANSCODED),
        (["-t", "1", "-c:v", "libx264", "-flags", "+ildct+ilme", "-c:a", "copy"], TranscodeProblem.UNSUPPORTED),
        (["-vn", "-c:a", "copy"], TranscodeProblem.UNREADABLE),
    ],
)
async def test_refuses_what_it_cannot_do(
    repo: Repository, tools: Tools, film: Path, tmp_path: Path, args: list[str], problem: TranscodeProblem
) -> None:
    source = tmp_path / "ABC-123.mp4"
    subprocess.run([tools.ffmpeg, "-v", "error", "-i", film, "-map", "0:v?", "-map", "0:a", *args, source], check=True)
    with pytest.raises(TranscodeTrouble) as caught:
        await _transcoder(repo, tools, tmp_path).run(await _job(repo, source))
    assert caught.value.problem == problem
    assert not list((tmp_path / "out").rglob("*.mp4"))


async def test_small_saving_is_skipped_unless_told(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    source = tmp_path / "ABC-123.mp4"
    squeezed = ["-c:v", "libx264", "-crf", "38", "-an"]
    subprocess.run([tools.ffmpeg, "-v", "error", "-i", film, *squeezed, source], check=True)
    job = await _job(repo, source)
    with pytest.raises(NotWorthIt, match="20%"):
        await _transcoder(repo, tools, tmp_path).run(job)
    row = await repo.transcode_job(job.id or 0)
    assert row is not None and row.step == TranscodeStep.NEW
    plan = plan_of(row)
    assert plan.estimate is not None and plan.trials

    plan.anyway = True
    row = await repo.change_transcode_job(row.id or 0, plan=plan.model_dump(mode="json"))
    assert (await _transcoder(repo, tools, tmp_path).run(row)).step == TranscodeStep.PLACED


async def test_the_saving_wanted_is_adjustable(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    transcoder = _transcoder(repo, tools, tmp_path)
    transcoder.config.min_saving_percent = 90
    with pytest.raises(NotWorthIt, match="90%"):
        await transcoder.run(await _job(repo, film))


FAULTS: list[tuple[list[str] | None, str]] = [
    (["-an"], "音轨"),
    (["-sn"], "字幕"),
    (["-map_chapters", "-1"], "章节"),
    (["-t", "6"], "帧数"),
    (None, "解码时有错误"),
]
"""合并以后动的手脚 (``None`` = 中间坏了一块), 与核对时说的原因."""


async def test_a_faulty_result_is_never_delivered(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    """少了音轨、字幕、章节、画面, 或不能完整播放: 不放进输出文件夹, 因此不会换进片库. 只转一次, 逐项核对."""

    def spoil(good: Path, args: list[str] | None) -> Path:
        bad = good.with_name("bad.mp4")
        if args is not None:
            cmd = [tools.ffmpeg, "-v", "error", "-y", "-i", good, "-map", "0", "-c", "copy", *args, bad]
            subprocess.run(cmd, check=True)
            return bad
        data = bytearray(good.read_bytes())
        middle = len(data) // 2
        data[middle : middle + 4000] = bytes(4000)
        bad.write_bytes(data)
        return bad

    class Faulty(Transcoder):
        async def _check(self, job: TranscodeJob, source: Source, joined: Path) -> TranscodeJob:
            for args, says in FAULTS:
                with pytest.raises(TranscodeTrouble) as caught:
                    await Transcoder._check(self, job, source, spoil(joined, args))
                assert caught.value.problem == TranscodeProblem.MISMATCH and says in caught.value.detail
            return await Transcoder._check(self, job, source, spoil(joined, ["-an"]))

    with pytest.raises(TranscodeTrouble, match="音轨"):
        await _transcoder(repo, tools, tmp_path, Faulty).run(await _job(repo, film))
    assert not list((tmp_path / "out").rglob("ABC-123*"))


async def test_a_changed_or_missing_source_stops(repo: Repository, tools: Tools, tmp_path: Path) -> None:
    """不需要 ffmpeg 能力以外的条件: 排队以后换过的文件不能接着转."""
    source = tmp_path / "ABC-123.mp4"
    source.write_bytes(b"one")
    job = await _job(repo, source)
    source.write_bytes(b"another")
    with pytest.raises(TranscodeTrouble, match="变过"):
        await _transcoder(repo, tools, tmp_path).run(job)
    source.unlink()
    with pytest.raises(TranscodeTrouble, match="不在了"):
        await _transcoder(repo, tools, tmp_path).run(job)


async def test_never_overwrites(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    taken = tmp_path / "out" / "ABC-123" / "ABC-123.mp4"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"mine")
    with pytest.raises(TranscodeTrouble) as caught:
        await _transcoder(repo, tools, tmp_path).run(await _job(repo, film))
    assert caught.value.problem == TranscodeProblem.TARGET_TAKEN
    assert taken.read_bytes() == b"mine"


async def test_held_films_wait(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    await repo.add_processing_holds([HoldEntry("ABC-123")])
    with pytest.raises(TranscodeWaits):
        await _transcoder(repo, tools, tmp_path).run(await _job(repo, film))


@pytest.mark.skipif(sys.platform != "win32", reason="别的系统可以覆盖打开着的文件")
async def test_a_held_chunk_gets_another_name(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    """放下的进程还开着原来那一段时, 重编的换一个名字."""
    transcoder = _transcoder(repo, tools, tmp_path)
    transcoder.work.mkdir(parents=True)
    held = transcoder.work / f"{0:09d}.chunk"
    held.write_bytes(b"left behind")
    with held.open("rb"):
        job = await transcoder.run(await _job(repo, film))
    assert job.step == TranscodeStep.PLACED
    assert [bool(chunk.name) for chunk in plan_of(job).chunks] == [True, False, False]
