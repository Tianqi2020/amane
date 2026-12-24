"""浏览器测试用的转码数据: 每种状态一件, 与取回影片的文件夹里一个待挑的文件. 由 ``scripts/e2e/seed.py`` 调用.

转码是暂停的, 不会真去找显卡. 文件只是占位, 内容不是视频.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from amane.cloud115.classify import match_key
from amane.db.transcode_models import (
    TranscodeJob,
    TranscodeOrigin,
    TranscodeProblem,
    TranscodeStatus,
    TranscodeStep,
    TranscodeVerdict,
)
from amane.transcode.probe import MediaFacts, VideoFacts
from amane.transcode.records import Compared, TranscodePlan

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

_GB = 10**9
#: 队列里的几件: 可以替换的 (在片库里)、换好了还没传的、有问题的、省得太少的、排队中的; 取回文件夹里没转过的.
TRANSCODE: dict[str, str] = {
    "ready": "ABC-001",
    "unsent": "ABC-002",
    "problem": "ABC-401",
    "skipped": "ABC-402",
    "pending": "ABC-403",
    "original": "ABC-404",
}


def transcode_folders(data_dir: Path) -> dict[str, Path]:
    """取回影片、转好的、换下来的各放在哪."""
    root = data_dir.resolve() / "transcode"
    return {name: root / name for name in ("fetched", "done", "replaced")}


def _facts(size: int, codec: str = "h264") -> MediaFacts:
    video = VideoFacts(index=0, codec=codec, width=1920, height=1080, frame_rate="60000/1001", time_base="1/90000")
    return MediaFacts(size=size, duration=7260.0, video=video)


async def add_transcodes(repo: Repository, data_dir: Path) -> None:
    folders = transcode_folders(data_dir)
    film = folders["fetched"] / TRANSCODE["original"]
    film.mkdir(parents=True)
    (film / f"{TRANSCODE['original']}.mp4").write_bytes(b"\0" * 2048)
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    def job(name: str, status: TranscodeStatus, plan: TranscodePlan) -> TranscodeJob:
        number = TRANSCODE[name]
        return TranscodeJob(
            origin=TranscodeOrigin.FOLDER,
            status=status,
            number=number,
            match_key=match_key(number),
            version="DMM",
            source=str(folders["fetched"] / number / f"{number}.mp4"),
            source_size=5 * _GB,
            source_mtime_ns=0,
            plan=plan.model_dump(mode="json"),
        )

    def finished(name: str, size: int, verdict: TranscodeVerdict, kept: str | None = None) -> TranscodeJob:
        compared = Compared(
            path=f"/media/{TRANSCODE[name]}.mp4",
            size=2 * _GB,
            codec="hevc",
            width=1920,
            height=1080,
            old_score=88.6,
            new_score=93.4,
        )
        plan = TranscodePlan(facts=_facts(5 * _GB), cq=27.0, scores=[93.0, 94.2], compare=compared, kept=kept)
        row = job(name, TranscodeStatus.DONE, plan)
        row.step, row.verdict, row.finished_at = TranscodeStep.FINISHED, verdict, now
        row.output, row.output_size = str(folders["done"] / TRANSCODE[name] / f"{TRANSCODE[name]}.mp4"), size
        return row

    ready = finished("ready", 23 * _GB // 10, TranscodeVerdict.BETTER)
    old = folders["replaced"] / TRANSCODE["unsent"] / f"{TRANSCODE['unsent']}.mp4"
    unsent = finished("unsent", 19 * _GB // 10, TranscodeVerdict.SMALLER, str(old))
    unsent.replaced_at = now
    problem = job("problem", TranscodeStatus.PROBLEM, TranscodePlan(facts=_facts(5 * _GB), cq=29.0, estimate=2 * _GB))
    problem.problem, problem.detail = TranscodeProblem.MISMATCH, "少了 3 帧"
    skipped = job(
        "skipped",
        TranscodeStatus.SKIPPED,
        TranscodePlan(facts=_facts(5 * _GB, "hevc"), cq=24.0, estimate=47 * _GB // 10),
    )
    skipped.problem, skipped.detail = TranscodeProblem.SMALL_SAVING, "画质达标时预计只省 6%, 不到设定的 20%"
    rows = [ready, unsent, problem, skipped, job("pending", TranscodeStatus.PENDING, TranscodePlan())]
    await repo.add_transcode_jobs(rows)
    await repo.set_transcode_state(paused=True)
