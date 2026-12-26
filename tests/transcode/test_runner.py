"""用真的 ffmpeg 走完整个流程 (编码器用 x265 代替显卡的). 本机没有合适的 ffmpeg 时跳过."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.concurrency import detached
from amane.concurrency.detached import Stalled
from amane.config.manager import TranscodeConfig, TranscodeProfile
from amane.db.repos import HoldEntry
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeProblem, TranscodeStep
from amane.library.presence import RootState
from amane.transcode import runner
from amane.transcode.encoder import Scene, Tools, decode
from amane.transcode.probe import Frames, MediaFacts, VideoFacts, read_facts
from amane.transcode.process import ToolStalled, run_tool
from amane.transcode.quality import Trial
from amane.transcode.records import (
    MARK,
    Chunk,
    LibraryScore,
    NotWorthIt,
    TranscodePlan,
    TranscodeTrouble,
    TranscodeWaits,
    plan_of,
)
from amane.transcode.runner import Hung, Source, Transcoder

from .conftest import stuck_stat, x265

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_VIDEO = VideoFacts(index=0, codec="h264", width=320, height=180, frame_rate="30", time_base="1/30")


def _transcoder(repo: Repository, tools: Tools, tmp_path: Path, kind: type[Transcoder] = Transcoder) -> Transcoder:
    output = tmp_path / "out"
    output.mkdir(exist_ok=True)
    return kind(
        repo=repo,
        tools=tools,
        # 画质目标写明, 不随默认值变: 这里的片段只有 0.4 秒, 开头的关键帧占得多, 试转的分数比整部偏高.
        config=TranscodeConfig(
            hardware_decode=False,
            score_threads=2,
            profiles={"小": TranscodeProfile(max_loss=3, max_loss_worst=6, good_enough=95)},
        ),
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


_LOST = TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, "编码失败")


async def test_a_disconnected_drive_is_not_a_missing_source(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """断线时读取立刻报错 (不是卡住), 不能记成原档没了."""
    transcoder = _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path)
    job = TranscodeJob(origin=TranscodeOrigin.PICKED, source=str(tmp_path / "no.mp4"), source_size=1, source_mtime_ns=1)
    with pytest.raises(TranscodeTrouble) as gone:
        await transcoder.open(job)
    assert gone.value.problem is TranscodeProblem.GONE

    monkeypatch.setattr(runner, "probe_root", lambda _root: RootState.UNREACHABLE)
    with pytest.raises(Stalled):
        await transcoder.open(job)


async def test_a_source_that_cannot_be_looked_at_is_not_missing(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x")
    real = Path.stat

    def stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == path:
            raise OSError(59, "网络错误")
        return real(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    job = TranscodeJob(origin=TranscodeOrigin.PICKED, source=str(path), source_size=1, source_mtime_ns=1)
    with pytest.raises(Stalled):
        await _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path).open(job)


@pytest.mark.parametrize("error", [_LOST, OSError(59, "网络错误")])
async def test_failing_on_a_lost_drive_is_not_the_files_fault(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def fails(_self: Transcoder, _job: TranscodeJob) -> TranscodeJob:
        raise error

    monkeypatch.setattr(Transcoder, "_run", fails)
    transcoder = _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path)
    job = TranscodeJob(origin=TranscodeOrigin.PICKED, source=str(tmp_path / "a.mp4"), source_size=1, source_mtime_ns=1)
    with pytest.raises(TranscodeTrouble):
        await transcoder.run(job)
    monkeypatch.setattr(runner, "probe_root", lambda _root: RootState.UNREACHABLE)
    with pytest.raises(Stalled):
        await transcoder.run(job)


async def test_yielding_again_and_again_leaves_no_pile_of_files(repo: Repository, tmp_path: Path) -> None:
    """每次让出显卡、暂停、重启都换一套临时文件名, 上一次的要清掉, 编好的各段留着."""

    class Interrupted(Transcoder):
        async def open(self, job: TranscodeJob) -> Source:
            return Source(Path(job.source), None, None)  # type: ignore[arg-type]

        def _target(self, job: TranscodeJob, facts: MediaFacts) -> Path:
            return self.output / "a.mp4"

        async def _encode(self, job: TranscodeJob, source: Source) -> TranscodeJob:
            for name in (f"000009000.{self._token}.part", f"sample.{self._token}.chunk", "scores.1.json"):
                (self.work / name).write_bytes(b"left")
            raise RuntimeError("让出显卡")

    plan = TranscodePlan(
        chunks=[Chunk(first=0, count=9000, size=1), Chunk(first=9000, count=1, size=1, name="b.chunk")]
    )
    row = TranscodeJob(
        origin=TranscodeOrigin.PICKED,
        step=TranscodeStep.CHOSEN,
        source=str(tmp_path / "a.mp4"),
        source_size=1,
        source_mtime_ns=1,
        plan=plan.model_dump(mode="json"),
    )
    [job] = await repo.add_transcode_jobs([row])
    work = tmp_path / "out" / "amane-transcode" / "1"
    work.mkdir(parents=True)
    for name in ("000000000.chunk", "b.chunk"):
        (work / name).write_bytes(b"x")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path, Interrupted).run(job)
        assert len(list(work.iterdir())) == 5


@pytest.mark.parametrize("abandoned", [False, True])
async def test_a_hung_program_is_not_blamed_on_a_drive_that_answers(
    repo: Repository, tmp_path: Path, abandoned: bool
) -> None:
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x")
    transcoder = _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path)
    if not abandoned:
        await transcoder._still_there(ToolStalled(1), path)
        return
    with pytest.raises(Hung):
        await transcoder._still_there(ToolStalled(1, abandoned=True), path)


async def test_a_hung_program_on_a_silent_drive_is_the_drive(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    """两个盘都要看: 比较时卡住的可能是片库那一份所在的盘."""
    source, tested = tmp_path / "a.mp4", tmp_path / "lib.mp4"
    source.write_bytes(b"x")
    monkeypatch.setattr(detached, "_THERE_S", 0.3)
    stuck_stat(monkeypatch, tested, hang)
    transcoder = _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path)

    async def stuck(*_: object, **__: object) -> None:
        raise ToolStalled(1)

    monkeypatch.setattr(runner, "run_tool", stuck)
    facts = MediaFacts(size=1, duration=1.0, video=_VIDEO)
    frames = Frames(range(30), Fraction(1, 30), Fraction(0), Fraction(30))
    with pytest.raises(Stalled) as caught:
        await transcoder.score(Scene(tested, 0, Fraction(0)), Source(source, facts, frames), (0, 30))
    assert not isinstance(caught.value, Hung)


async def test_a_decode_of_an_mp4_with_chapters_and_subtitles_is_quiet(tools: Tools, film: Path) -> None:
    """``film`` 同时有章节和 mov_text 字幕: ffmpeg 9.1 不带 ``-ignore_chapters`` 时报章节的告警."""
    _, said = await run_tool(decode(tools, film, hardware_decode=False, mp4=True))
    assert said == ""


@pytest.mark.asyncio(loop_scope="function")
async def test_a_stale_plan_does_not_drop_the_version_number(repo: Repository, tmp_path: Path) -> None:
    source = tmp_path / "a.mp4"
    source.write_bytes(b"x")
    job = await _job(repo, source)
    job = await repo.change_transcode_job(job.id or 0, output_sha1="AB")
    stale = dict(job.plan)
    assert await repo.transcode_generation(job.id or 0) == 1
    job = await repo.change_transcode_job(job.id or 0, plan=stale)
    assert job.plan["generations"] == {"AB": 1}


class _Measured(Transcoder):
    """试转由算式代替: 每个片段的分数是 ``99 - (cq - 20) / 2``. ``stop_after``: 试过这么多个数值后打断."""

    tried: list[tuple[int, float]]
    stop_after: int
    curve: Callable[[float], float] = staticmethod(lambda cq: 99 - (cq - 20) / 2)

    async def _try(self, source: Source, spans: object, cq: float) -> Trial:
        assert isinstance(spans, list)
        if len(self.tried) >= self.stop_after:
            raise RuntimeError("让出显卡")
        self.tried.append((len(spans), cq))
        score = self.curve(cq)
        return Trial(cq=cq, scores=(score,) * len(spans), size=round(1e6 * 2 ** ((40 - cq) / 6)), seconds=10)


def _measured(repo: Repository, tmp_path: Path, config: TranscodeConfig, stop_after: int = 99) -> _Measured:
    transcoder = _Measured(
        repo=repo,
        tools=Tools(Path("ffmpeg"), Path("ffprobe")),
        config=config,
        output=tmp_path,
        work=tmp_path / "work",
        encoder=x265,
    )
    transcoder.tried, transcoder.stop_after = [], stop_after
    return transcoder


_LONG = Source(
    Path("a.mp4"),
    MediaFacts(size=10**12, duration=1000.0, video=_VIDEO),
    Frames(range(30_000), Fraction(1, 30), Fraction(0), Fraction(30)),
)


async def _queued(repo: Repository, tmp_path: Path, plan: TranscodePlan | None = None) -> TranscodeJob:
    row = TranscodeJob(
        origin=TranscodeOrigin.PICKED,
        source=str(tmp_path / "a.mp4"),
        source_size=1,
        source_mtime_ns=1,
        source_sha1="AB",
        plan=(plan or TranscodePlan(anyway=True)).model_dump(mode="json"),
    )
    [job] = await repo.add_transcode_jobs([row])
    return job


@pytest.mark.parametrize(
    ("profile", "beat", "held", "cq"),
    [
        ("小", True, None, 34.0),
        ("大", True, None, 28.0),
        ("小", True, 94.0, 28.5),
        ("小", True, 99.0, 24.0),
        ("小", False, 99.0, 34.0),
    ],
    ids=["小", "大", "比片库高一点", "不超过参照减允许的", "不看片库"],
)
async def test_the_chosen_profile_and_the_library_copy_decide(
    repo: Repository, tmp_path: Path, profile: str, beat: bool, held: float | None, cq: float
) -> None:
    config = TranscodeConfig(profile=profile)
    config.profiles[profile].beat_library = beat
    asked: list[int | None] = []

    async def library(job: TranscodeJob, _transcoder: Transcoder) -> LibraryScore | None:
        asked.append(job.id)
        return None if held is None else LibraryScore(path="old.mp4", size=1, mtime_ns=2, score=held)

    transcoder = _measured(repo, tmp_path, config)
    transcoder.library_score = library
    job = await transcoder._choose(await _queued(repo, tmp_path), _LONG)
    plan = plan_of(job)
    assert plan.cq is not None and abs(plan.cq - cq) <= 0.5
    assert plan.profile == profile
    assert bool(asked) is beat


def _bent(knee: float, gentle: float, cliff: float, steep: float) -> Callable[[float], float]:
    """到 ``knee`` 为止不掉分, 之后每级掉 ``gentle``, 过了 ``cliff`` 每级掉 ``steep``."""
    return lambda cq: 99 - gentle * max(min(cq, cliff) - knee, 0) - steep * max(cq - cliff, 0)


@pytest.mark.parametrize(
    ("first", "second", "curve"),
    [("小", "大", _bent(20, 0.6, 30, 5)), ("大", "小", _bent(22, 0.4, 32, 3))],
    ids=["小换大", "大换小"],
)
async def test_trials_taken_over_from_another_profile_do_not_count(
    repo: Repository, tmp_path: Path, first: str, second: str, curve: Callable[[float], float]
) -> None:
    async def chosen(profile: str, job: TranscodeJob) -> TranscodeJob:
        transcoder = _measured(repo, tmp_path, TranscodeConfig(profile=profile))
        transcoder.curve = curve
        return await transcoder._choose(job, _LONG)

    fresh = plan_of(await chosen(second, await _queued(repo, tmp_path / "fresh"))).cq
    taken = plan_of(await chosen(first, await _queued(repo, tmp_path / "first")))
    again = await _queued(repo, tmp_path / "again", plan=TranscodePlan(anyway=True, trials=taken.trials))
    cq = plan_of(await chosen(second, again)).cq
    assert cq is not None and fresh is not None and abs(cq - fresh) <= 0.5


async def test_the_library_copy_is_scored_once(repo: Repository, tmp_path: Path) -> None:
    held = LibraryScore(path="old.mp4", size=1, mtime_ns=2, score=94.0)

    async def library(job: TranscodeJob, _transcoder: Transcoder) -> LibraryScore | None:
        return plan_of(job).library or held

    first = _measured(repo, tmp_path, TranscodeConfig(), stop_after=0)
    first.library_score = library
    job = await _queued(repo, tmp_path)
    with pytest.raises(RuntimeError):
        await first._choose(job, _LONG)
    row = await repo.transcode_job(job.id or 0)
    assert row is not None and plan_of(row).library == held, "打完分就记下, 试转还没做完也在"


async def test_interrupted_sampling_goes_on_where_it_stopped(repo: Repository, tmp_path: Path) -> None:
    first = _measured(repo, tmp_path, TranscodeConfig(), stop_after=2)
    job = await _queued(repo, tmp_path)
    with pytest.raises(RuntimeError):
        await first._choose(job, _LONG)
    row = await repo.transcode_job(job.id or 0)
    assert row is not None and row.step == TranscodeStep.NEW
    assert [trial.cq for trial in plan_of(row).trials] == [cq for _, cq in first.tried]

    second = _measured(repo, tmp_path, TranscodeConfig())
    done = await second._choose(row, _LONG)
    plan = plan_of(done)
    assert done.step == TranscodeStep.CHOSEN
    sampled = [cq for count, cq in second.tried if count == 8]
    assert not {cq for _, cq in first.tried} & set(sampled), "试过的又试了一遍"
    assert {len(trial.scores) for trial in plan.trials} == {8}, "核对用的那组位置不记在这里"
