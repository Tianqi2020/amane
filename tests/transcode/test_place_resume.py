"""外挂字幕已复制、成片还没放好时被取消, 重做后字幕要算本件的."""

import asyncio
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from amane.config.manager import TranscodeConfig
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin
from amane.transcode import runner
from amane.transcode.encoder import Tools
from amane.transcode.probe import Frames, MediaFacts, VideoFacts
from amane.transcode.records import plan_of
from amane.transcode.runner import Source, Transcoder

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_subtitles_copied_before_a_cancel_still_belong_to_the_job(
    repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "in" / "ABC-123.mkv"
    source.parent.mkdir()
    source.write_bytes(b"source")
    source.with_name("ABC-123.zh.srt").write_bytes(b"subtitle")
    work = tmp_path / "work"
    work.mkdir()
    joined = work / "joined.mp4"
    joined.write_bytes(b"result")
    target = tmp_path / "out" / "ABC-123" / "ABC-123.mp4"
    [job] = await repo.add_transcode_jobs(
        [TranscodeJob(origin=TranscodeOrigin.PICKED, source=str(source), source_size=6, source_mtime_ns=1)]
    )
    transcoder = Transcoder(
        repo=repo,
        tools=Tools(Path("ffmpeg"), Path("ffprobe")),
        config=TranscodeConfig(),
        output=tmp_path / "out",
        work=work,
    )
    video = VideoFacts(index=0, codec="h264", width=320, height=180, frame_rate="30", time_base="1/30")
    facts = MediaFacts(size=6, duration=1.0, video=video)
    read = Source(source, facts, Frames(range(30), Fraction(1, 30), Fraction(0), Fraction(30)))

    entered, release = threading.Event(), threading.Event()
    real = runner._flush

    def held(path: Path) -> None:
        entered.set()
        release.wait(10)

    monkeypatch.setattr(runner, "_flush", held)
    task = asyncio.create_task(transcoder._place(job, read, joined, target))
    async with asyncio.timeout(20):
        while not entered.is_set():
            await asyncio.sleep(0.01)
    copy = target.with_name("ABC-123.zh.srt")
    assert copy.exists() and not target.exists()  # 字幕放好了, 成片还没有
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()

    monkeypatch.setattr(runner, "_flush", real)
    again = await repo.transcode_job(job.id)  # 服务重做时读的是库里现在的
    done = await transcoder._place(again, read, joined, target)

    assert target.exists()
    assert plan_of(done).extras == [str(copy)], (
        f"字幕 {copy.name} 在输出文件夹里, 记下的 extras 是 {plan_of(done).extras}"
    )
