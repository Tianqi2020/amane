"""转好的一份与片库里现有的一份比: 都以原档为准, 在相同的几个位置算画质分."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..cloud115.parts import special_of
from ..concurrency.detached import within
from ..db.transcode_models import TranscodeVerdict
from ..parsing import parse_file_info
from .encoder import Scene
from .probe import Unreadable, read_facts, read_frames
from .quality import BETTER
from .records import Compared, LibraryScore, TranscodeTrouble, ensure_free, plan_of
from .runner import Stage, confirm_reachable

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.transcode_models import TranscodeJob
    from .probe import Frames, MediaFacts
    from .runner import Source, Transcoder

logger = structlog.get_logger()

_SMALLER = 0.98
_DURATION_SLACK_S = 3.0
_SHIFTS = (0, -1, 1, -2, 2)
"""两份的帧对不齐时分数会低得离谱. 有的软件转码时丢掉开头一两帧, 因此前后各试两帧."""
_ALIGN_FRAMES = 48


@dataclass(frozen=True, slots=True)
class Outcome:
    verdict: TranscodeVerdict
    media_file_id: int | None = None
    compared: Compared | None = None


def _part(path: str) -> int | None:
    """片库里一个视频的分集号; 特典和正片分开."""
    special = special_of(Path(path).stem)
    return parse_file_info(path).cd if special is None else special


def copy_of(job: TranscodeJob, copies: list[MediaFile]) -> MediaFile | None:
    """片库里与这份原档对应的视频: 分集号相同的里面最大的."""
    same = [item for item in copies if _part(item.path) == job.cd]
    return max(same, key=lambda item: item.size or 0, default=None)


async def _library_copy(job: TranscodeJob, transcoder: Transcoder) -> MediaFile | None:
    copies = await transcoder.repo.library_copies(job.number, job.variant) if job.number else []
    return copy_of(job, copies)


async def _measure(job: TranscodeJob, path: Path, transcoder: Transcoder) -> tuple[MediaFacts, float] | str:
    """片库里那一份的信息与画质分; 比不了时返回原因, 盘没有响应或读不到抛 ``Stalled``."""
    try:
        source = await transcoder.open(job)
        facts = await read_facts(transcoder.tools.ffprobe, path)
        apart = abs(facts.duration - source.facts.duration)
        if apart > _DURATION_SLACK_S:
            return f"时长差 {apart:.0f} 秒, 可能不是同一个版本"
        return facts, await _score(path, facts, source, transcoder)
    except (Unreadable, OSError, TranscodeTrouble) as exc:
        await confirm_reachable(path, Path(job.source))
        return str(exc)


async def library_score(job: TranscodeJob, transcoder: Transcoder) -> LibraryScore | None:
    """片库里现有那一份的画质分, 选质量数值时用. 没有对应的、就是原档自己、比不了时为空; 盘没有响应抛 ``Stalled``.

    记录里已经有、文件没变的直接用.
    """
    media = await _library_copy(job, transcoder)
    if media is None or Path(media.path) == Path(job.source):
        return None
    await ensure_free(transcoder.repo, job.number, [media.path])
    path = Path(media.path)
    try:
        stat = await within(path.stat, path=path)
    except OSError:
        stat = None  # 下面打分时再分清是文件有问题还是盘读不到
    known = plan_of(job).library
    if (
        stat is not None
        and known is not None
        and (known.path, known.size, known.mtime_ns) == (media.path, stat.st_size, stat.st_mtime_ns)
    ):
        return known
    transcoder.progress.enter(Stage.COMPARING)
    found = await _measure(job, path, transcoder)
    if isinstance(found, str):
        logger.warning("library copy cannot be scored", path=media.path, reason=found)
        return None
    if stat is None:
        stat = await within(path.stat, path=path)
    return LibraryScore(path=media.path, size=stat.st_size, mtime_ns=stat.st_mtime_ns, score=found[1])


async def compare(job: TranscodeJob, transcoder: Transcoder) -> Outcome:
    """比不了时 ``UNKNOWN``, 不影响转码的结果. 盘没有响应或读不到抛 ``Stalled``, 以后再比: 结论一下, 原档可能就删了."""
    media = await _library_copy(job, transcoder)
    if media is None:
        return Outcome(TranscodeVerdict.ABSENT)
    transcoder.progress.enter(Stage.COMPARING)
    await ensure_free(transcoder.repo, job.number, [media.path])
    path = Path(media.path)
    unknown = Compared(path=media.path, size=media.size or 0)

    if path == Path(job.source):
        return Outcome(TranscodeVerdict.ORIGINAL, media.id, Compared(path=media.path, size=job.source_size))
    found = await _measure(job, path, transcoder)
    if isinstance(found, str):
        return Outcome(TranscodeVerdict.UNKNOWN, media.id, unknown.model_copy(update={"note": found}))
    facts, old = found
    new = plan_of(job).score
    video = facts.video
    compared = Compared(
        path=media.path,
        size=facts.size,
        codec=video.codec,
        width=video.width,
        height=video.height,
        old_score=old,
        new_score=new,
    )
    return Outcome(judge(old, new, facts.size, job.output_size), media.id, compared)


def judge(old: float, new: float | None, old_size: int, new_size: int | None) -> TranscodeVerdict:
    if new is None or new_size is None:
        return TranscodeVerdict.UNKNOWN
    if new - old >= BETTER:
        return TranscodeVerdict.BETTER
    if old - new < BETTER and new_size < old_size * _SMALLER:
        return TranscodeVerdict.SMALLER
    return TranscodeVerdict.WORSE


async def _score(path: Path, facts: MediaFacts, source: Source, transcoder: Transcoder) -> float:
    frames = await read_frames(transcoder.tools.ffprobe, path, facts)
    spans = transcoder.check_windows(source)
    shape = (facts.video.width, facts.video.height)

    async def score(span: tuple[int, int], shift: int) -> float:
        first = min(max(_same_moment(source.frames, span[0], frames) + shift, 0), frames.total - 1)
        return await transcoder.score(Scene(path, facts.video.index, frames.cut(first)), source, span, shape)

    first, count = spans[0]
    probe = (first, min(count, _ALIGN_FRAMES))
    aligned = {shift: await score(probe, shift) for shift in _SHIFTS}
    best = max(_SHIFTS, key=lambda shift: aligned[shift])  # 分数相同时取靠前的, 即不移动
    if best:
        logger.info("library copy is shifted", path=str(path), frames=best)
    scores = [await score(span, best) for span in spans]
    return sum(scores) / len(scores)


def _same_moment(original: Frames, index: int, copy: Frames) -> int:
    """原档的第 ``index`` 帧在另一份里是第几帧."""
    if copy.total == original.total:
        return index
    return copy.at(float(original.played(index)))
