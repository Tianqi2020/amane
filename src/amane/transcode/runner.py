"""转一个文件: 试片段选质量数值 → 分段编码 → 合并 → 核对 → 放进输出文件夹.

- 每一步做完就记进 ``transcode_jobs``, 任何时候取消都可以, 下次从没做完的那一步接着做; 编到一半的那一段重编.
- 原档只读. 有一项核对不过就不算完成.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel

from ..cloud115.jobs.local import film_folder
from ..cloud115.stops import KEEP_FREE
from ..concurrency.detached import Stalled, progressing, within
from ..db.transcode_models import TranscodeProblem, TranscodeStep
from ..library import fsops
from ..library.discard_pack import safe_name
from ..library.pack_io import sha1_of
from ..library.presence import Presence, RootState, probe_path, probe_root
from ..library.rules import PART_SUFFIX
from . import encoder
from .encoder import Scene, Tools
from .probe import MediaFacts, Unreadable, read_facts, read_frames
from .process import ToolFailed, ToolStalled, run_tool
from .quality import BETTER, MAX_TRIALS, REFERENCE_CQ, Goal, Trial, best, next_cq, windows
from .records import (
    MARK,
    Chunk,
    LibraryScore,
    TranscodePlan,
    TranscodeTrouble,
    comment_for,
    plan_of,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Awaitable, Sequence

    from ..config.manager import TranscodeConfig
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob
    from .encoder import EncoderArgs
    from .probe import Frames

logger = structlog.get_logger()

_GB = 1024**3
_SAMPLES, _CHECKS = 8, 4
_WINDOW_S = 10.0
_CHUNK, _CHUNK_LARGE = 9000, 4500
"""一段多少帧. 让出显卡时正在编的这一段作废, 因此不能太长."""
_SLACK = 3.0
"""整部的分数与试转时差这么多以内算正常."""
_DURATION_SLACK_S = 1.0
_READ_PATIENCE_S = 600.0
"""读整个文件时这么久读不到下一块, 算盘没有响应."""
DISC_IMAGES = frozenset({".iso", ".img", ".mdf", ".nrg", ".vob", ".ifo"})
SIDE_SUBTITLES = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})


class Hung(Stalled):
    """盘有回应, 外部程序却结束不掉: 多半是显卡卡死. 与盘没有响应一样过一会再做, 但连续几次以后记为有问题."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.args = (f"程序卡死, 结束它以后仍不退出 (盘有回应, 可能是显卡): {path}",)


def _root_readable(path: Path) -> bool:
    """(同步)"""
    return probe_root(path.anchor or path.parent) is RootState.READABLE


def _unreadable(path: Path) -> bool:
    """(同步) 读不到 ``path``, 也不能断定它不在: 读取出错, 或它所在的盘根读不出."""
    return probe_path(path) is Presence.UNKNOWN or not _root_readable(path)


def _surely_gone(path: Path) -> bool:
    """(同步)"""
    return probe_path(path) is Presence.ABSENT and _root_readable(path)


async def confirm_reachable(*paths: Path) -> None:
    """断定文件或它的内容有问题之前调: 盘读不到时抛 ``Stalled``."""
    for path in paths:
        if await within(partial(_unreadable, path), path=path):
            raise Stalled(path)


class Stage(StrEnum):
    """正在做的事, 给界面看."""

    READING = "reading"
    SAMPLING = "sampling"
    ENCODING = "encoding"
    JOINING = "joining"
    CHECKING = "checking"
    PLACING = "placing"
    COMPARING = "comparing"


@dataclass(slots=True)
class Progress:
    """给界面看的进度, 只在内存里."""

    stage: Stage = Stage.READING
    done: int = 0
    total: int = 0
    """编码与核对时是帧数, 试片段时是试到第几个数值."""
    fps: float = 0.0
    _since: float = field(default=0.0, repr=False)
    _base: int = field(default=0, repr=False)

    def enter(self, stage: Stage, *, done: int = 0, total: int = 0) -> None:
        self.stage, self.done, self.total, self.fps = stage, done, total, 0.0
        self._since, self._base = time.monotonic(), done

    def reach(self, done: int) -> None:
        self.done = done
        if (spent := time.monotonic() - self._since) > 1:
            self.fps = (done - self._base) / spent


class _Vmaf(BaseModel):
    vmaf: float


class _Frame(BaseModel):
    metrics: _Vmaf


class _Scores(BaseModel):
    frames: list[_Frame]


@dataclass(frozen=True, slots=True)
class Source:
    """原档读出来的全部信息."""

    path: Path
    facts: MediaFacts
    frames: Frames


@dataclass(slots=True)
class Transcoder:
    repo: Repository
    tools: Tools
    config: TranscodeConfig
    output: Path
    """输出文件夹."""
    work: Path
    """这件事自己的临时文件夹."""
    encoder: EncoderArgs = encoder.nvenc
    window_s: float = _WINDOW_S
    """试转与核对时每个片段几秒."""
    progress: Progress = field(default_factory=Progress)
    library_score: Callable[[TranscodeJob, Transcoder], Awaitable[LibraryScore | None]] | None = None
    """片库里现有那一份的画质分 (``compare.py::library_score``); 空 = 不看片库."""
    chunk_frames: Callable[[MediaFacts], int] = field(
        default=lambda facts: _CHUNK if facts.video.pixels <= encoder.LARGE else _CHUNK_LARGE
    )
    _source: Source | None = field(default=None, repr=False)
    _token: str = field(default_factory=lambda: uuid.uuid4().hex[:8], repr=False)
    """外部程序写的临时文件带着它: 以前放下的进程可能还在写它自己那些, 重试不能用同样的名字."""

    async def run(self, job: TranscodeJob) -> TranscodeJob:
        """做到放进输出文件夹为止. 转不了抛 ``TranscodeTrouble``, 盘没有响应或读不到抛 ``Stalled``."""
        try:
            return await self._run(job)
        except TranscodeTrouble:
            await confirm_reachable(Path(job.source), self.output)  # 断线时立刻报的错不算这个文件的问题
            raise
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise  # 整个转码都停下
            await confirm_reachable(Path(job.source), self.output)
            raise TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, f"{type(exc).__name__}: {exc}") from exc

    async def _run(self, job: TranscodeJob) -> TranscodeJob:
        if job.step in (TranscodeStep.PLACED, TranscodeStep.FINISHED):
            return job
        self.progress.enter(Stage.READING)
        source = await self.open(job)
        target = self._target(job, source.facts)
        await asyncio.to_thread(self.work.mkdir, parents=True, exist_ok=True)
        kept = {self._chunk_path(chunk.first, chunk.name).name for chunk in plan_of(job).chunks}
        await asyncio.to_thread(_sweep, self.work, kept)
        if job.step == TranscodeStep.NEW:
            job = await self._choose(job, source)
        job = await self._encode(job, source)  # 各段都在时只是核对一遍
        joined = await self._join(job, source)
        job = await self._check(job, source, joined)
        return await self._place(job, source, joined, target)

    async def _save(self, job: TranscodeJob, plan: TranscodePlan, step: TranscodeStep | None = None) -> TranscodeJob:
        assert job.id is not None
        return await self.repo.change_transcode_job(job.id, plan=plan.model_dump(mode="json"), step=step or job.step)

    # --- 原档 ---

    async def open(self, job: TranscodeJob) -> Source:
        """核对原档没有变过, 读出它的信息. 同一件事里只读一次."""
        if self._source is None:
            self._source = await self._read(job)
        return self._source

    async def _read(self, job: TranscodeJob) -> Source:
        path = Path(job.source)
        try:
            stat = await within(path.stat, path=path)
        except OSError as exc:
            if not await within(partial(_surely_gone, path), path=path):
                raise Stalled(path) from exc
            raise TranscodeTrouble(TranscodeProblem.GONE, f"原档不在了: {path}") from exc
        if (stat.st_size, stat.st_mtime_ns) != (job.source_size, job.source_mtime_ns):
            raise TranscodeTrouble(TranscodeProblem.GONE, "原档在排队以后变过. 点「重试」按现在的原档从头重转")
        if path.suffix.lower() in DISC_IMAGES:
            raise TranscodeTrouble(TranscodeProblem.DISC_IMAGE, "光盘镜像要先转成普通的视频文件")
        try:
            facts = await read_facts(self.tools.ffprobe, path)
            suitable(facts)
            frames = await read_frames(self.tools.ffprobe, path, facts)
        except Unreadable as exc:
            detail = (  # (fork, Q616) 中文原因与能做什么在前, 原文附后
                "读不出视频信息, 原档可能没下完或已经损坏. 重新取回原档 (覆盖这个文件) 后点「重试」, "
                f"不要了就点「取消」. 原始信息: {exc}"
            )
            raise TranscodeTrouble(TranscodeProblem.UNREADABLE, detail) from exc
        return Source(path, facts, frames)

    def _target(self, job: TranscodeJob, facts: MediaFacts) -> Path:
        path = Path(job.source)
        place = plan_of(job).folder
        folder = (
            film_folder(self.output, job.number, job.variant, place)
            if job.number
            else self.output / safe_name(path.stem)
        )
        target = folder / (path.stem + encoder.container_for(facts))
        if target.exists():
            raise TranscodeTrouble(TranscodeProblem.TARGET_TAKEN, f"{target} 已经有了, 没有覆盖")
        return target

    # --- 选质量数值 ---

    async def _choose(self, job: TranscodeJob, source: Source) -> TranscodeJob:
        if job.source_sha1 is None:
            assert job.id is not None
            read = partial(sha1_of, source.path)
            sha1 = await progressing(read, patience=_READ_PATIENCE_S, path=source.path)
            job = await self.repo.change_transcode_job(job.id, source_sha1=sha1.upper())
        facts, frames = source.facts, source.frames
        plan = plan_of(job).model_copy(update={"facts": facts, "frames": frames.total, "chunks": []})
        length = self._window(facts)
        profile = self.config.chosen
        enough = profile.good_enough
        look = self.library_score if profile.beat_library else None
        if look is not None and (held := await look(job, self)) is not None:
            enough = max(enough, held.score + BETTER + 0.1)  # 高出一点才换得进片库
            plan = plan.model_copy(update={"library": held})
            job = await self._save(job, plan)  # 马上记下: 打分慢, 停下以后不再打一次
        goal = Goal(profile.max_loss, profile.max_loss_worst, enough)
        plan = plan.model_copy(update={"profile": self.config.profile})

        async def keep(trials: list[Trial]) -> None:
            nonlocal job
            job = await self._save(job, plan.model_copy(update={"trials": trials}))

        trials = await self._search(source, windows(frames.total, length, _SAMPLES), goal, plan.trials, None, keep)
        chosen = best(trials, goal)
        # 换几个位置再试一次: 选中的数值在没试过的地方也要达标, 否则按这几个位置重新选.
        checks = await self._search(source, windows(frames.total, length, _CHECKS, between=True), goal, [], chosen.cq)
        sure = best(checks, goal)
        rest = max(facts.size - frames.size, 0)
        estimate = round(max(sure.bitrate, chosen.bitrate) * float(frames.seconds) / 8) + rest
        plan = plan.model_copy(
            update={
                "trials": trials,
                "cq": sure.cq,
                "estimate": estimate,
                "settings": self.encoder(facts.video, sure.cq),
                "expected": list(sure.scores),
                "whole": not frames.known,
            }
        )
        return await self._save(job, plan, TranscodeStep.CHOSEN)

    async def _search(
        self,
        source: Source,
        spans: Sequence[tuple[int, int]],
        goal: Goal,
        known: Sequence[Trial],
        start: float | None,
        keep: Callable[[list[Trial]], Awaitable[None]] | None = None,
    ) -> list[Trial]:
        """``known``: 上次试过的. ``start``: 参照之后先试这个数值, 达标就不再试更大的.

        ``keep``: 每试完一个数值就交给它记下, 中途停下后不用从头来.
        """
        trials = [trial for trial in known if len(trial.scores) == len(spans)]
        if not trials or trials[0].cq != REFERENCE_CQ:
            trials = []
        self.progress.enter(Stage.SAMPLING, done=len(trials))
        limit = len(trials) + MAX_TRIALS  # 沿用的不占次数: 换了档位照样能找到
        while (cq := next_cq(trials, goal, limit)) is not None:
            if start is not None and len(trials) == 1:
                cq = start
            if any(trial.cq == cq for trial in trials):
                break
            trials.append(await self._try(source, spans, cq))
            self.progress.done = len(trials)
            if keep is not None:
                await keep(list(trials))
            if start is not None and len(trials) == 2 and goal.margin(trials[1], trials[0]) >= 0:
                break
        return trials

    async def _try(self, source: Source, spans: Sequence[tuple[int, int]], cq: float) -> Trial:
        settings, clip = self.encoder(source.facts.video, cq), self.work / f"sample.{self._token}.chunk"
        scores: list[float] = []
        size = 0
        for span in spans:
            await self._encode_span(source, clip, span, settings)
            size += (await asyncio.to_thread(clip.stat)).st_size
            scores.append(await self.score(Scene(clip, 0, source.frames.cut(0)), source, span))
        seconds = sum(
            float(source.frames.played(first + count) - source.frames.played(first)) for first, count in spans
        )
        with suppress(OSError):
            await asyncio.to_thread(clip.unlink, missing_ok=True)
        return Trial(cq=cq, scores=tuple(scores), size=size, seconds=seconds)

    async def score(
        self, tested: Scene, source: Source, span: tuple[int, int], shape: tuple[int, int] | None = None
    ) -> float:
        """``tested`` 从它的起点起, 与原档的 ``span`` 逐帧比, 返回平均分. ``shape``: 它的画面大小与原档不同时给出."""
        first, count = span
        video = source.facts.video
        original = Scene(source.path, video.index, source.frames.cut(first))
        report = self.work / f"scores.{uuid.uuid4().hex[:8]}.json"
        await asyncio.to_thread(self.work.mkdir, parents=True, exist_ok=True)
        threads = self.config.score_threads
        cmd = encoder.score(self.tools, tested, original, video, count, threads, shape=shape, report=report.name)
        try:
            await run_tool(cmd, cwd=self.work)
            scores = _Scores.model_validate(json.loads(await asyncio.to_thread(report.read_bytes)))
            with suppress(OSError):
                await asyncio.to_thread(report.unlink, missing_ok=True)
        except (ToolFailed, OSError, ValueError) as exc:
            if isinstance(exc, ToolStalled):
                await self._still_there(exc, source.path, Path(tested.path))
            raise TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, f"算不出画质分: {exc}") from exc
        if len(scores.frames) < count * 0.98 // encoder.every(video):
            raise TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, "算画质分时两边的帧数对不上")
        return sum(frame.metrics.vmaf for frame in scores.frames) / len(scores.frames)

    # --- 编码 ---

    async def _encode_span(
        self,
        source: Source,
        target: Path,
        span: tuple[int, int],
        settings: Sequence[str],
        on_frame: Callable[[int], None] = lambda _frame: None,
    ) -> int:
        """编一段, 返回编出的帧数."""
        seen = 0

        def note(line: str) -> bool:
            nonlocal seen
            if (frame := encoder.frame_in(line)) is None or frame == seen:
                return False
            seen = frame
            on_frame(frame)
            return True

        cmd = encoder.encode(
            self.tools,
            source.path,
            target,
            source.facts,
            source.frames,
            span,
            settings,
            hardware_decode=self.config.hardware_decode,
        )
        try:
            await run_tool(cmd, on_line=note)
        except ToolFailed as exc:
            if isinstance(exc, ToolStalled):
                await self._still_there(exc, source.path)
            raise TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, f"编码失败: {exc}") from exc
        return seen

    def _spans(self, source: Source, plan: TranscodePlan) -> list[tuple[int, int]]:
        total = source.frames.total
        size = total if plan.whole else self.chunk_frames(source.facts)
        spans = [(first, min(size, total - first)) for first in range(0, total, size)]
        if len(spans) > 1 and spans[-1][1] < size // 10:  # 尾巴太短的并进前一段
            tail = spans.pop()
            spans[-1] = (spans[-1][0], spans[-1][1] + tail[1])
        return spans

    async def _still_there(self, stalled: ToolStalled, *paths: Path) -> None:
        """程序卡住以后分清是不是它读的盘没有响应: 是的话抛 ``Stalled``, 编好的各段留着, 过一会再做.

        盘有回应而程序结束不掉抛 ``Hung``.
        """
        for path in paths:
            with suppress(OSError):
                await within(path.stat, path=path)
        if stalled.abandoned:
            await confirm_reachable(*paths)
            raise Hung(paths[0]) from stalled

    def _chunk_path(self, first: int, name: str = "") -> Path:
        """扩展名不用视频的: 输出文件夹万一在媒体库里, 扫描不会把它当成影片."""
        return self.work / (name or f"{first:09d}.chunk")

    async def _encode(self, job: TranscodeJob, source: Source) -> TranscodeJob:
        plan = plan_of(job)
        await asyncio.to_thread(self._check_room, source.facts, plan)
        done = {chunk.first: chunk for chunk in plan.chunks}
        spans = self._spans(source, plan)
        for first, count in spans:
            kept = done.get(first)
            path = self._chunk_path(first, kept.name if kept is not None else "")
            if kept is not None and kept.count == count and await asyncio.to_thread(_size, path) == kept.size:
                continue
            self.progress.enter(Stage.ENCODING, done=first, total=source.frames.total)
            path = self._chunk_path(first)
            part = self.work / f"{first:09d}.{self._token}.part"
            seen = await self._encode_span(
                source, part, (first, count), plan.settings, lambda frame, base=first: self.progress.reach(base + frame)
            )
            if seen != count:
                if plan.whole:
                    raise TranscodeTrouble(
                        TranscodeProblem.MISMATCH, f"原档有 {source.frames.total} 帧, 只解出 {seen} 帧: 原档可能有损坏"
                    )
                logger.info("transcode falls back to a single pass", job=job.id, chunk=first, expected=count, got=seen)
                plan = plan.model_copy(update={"whole": True, "chunks": []})
                return await self._encode(await self._save(job, plan), source)
            name = ""
            await asyncio.to_thread(_flush, part)  # 断电也不丢编好的段
            try:
                await asyncio.to_thread(part.replace, path)
            except PermissionError:  # 放下的进程还开着原来那一段
                name = f"{first:09d}.{self._token}.chunk"
                path = self._chunk_path(first, name)
                await asyncio.to_thread(part.replace, path)
            size = (await asyncio.to_thread(path.stat)).st_size
            chunk = Chunk(first=first, count=count, size=size, name=name)
            chunks = [item for item in plan.chunks if item.first != first]
            plan = plan.model_copy(update={"chunks": sorted([*chunks, chunk], key=lambda item: item.first), "hangs": 0})
            job = await self._save(job, plan)
        return await self._save(job, plan, TranscodeStep.ENCODED)

    def _check_room(self, facts: MediaFacts, plan: TranscodePlan) -> None:
        """各段与合并好的文件会同时在硬盘上."""
        need = round((plan.estimate or facts.size) * 2.3) - sum(chunk.size for chunk in plan.chunks)
        free = shutil.disk_usage(self.work).free
        if free - need < KEEP_FREE:
            raise OSError(
                errno.ENOSPC,
                f"输出文件夹只剩 {free / _GB:.0f} GB, 转这一部要用 {need / _GB:.0f} GB, 还要留出 {KEEP_FREE // _GB} GB",
            )

    # --- 合并与核对 ---

    async def _join(self, job: TranscodeJob, source: Source) -> Path:
        plan = plan_of(job)
        self.progress.enter(Stage.JOINING)
        target = self.work / f"joined.{self._token}{encoder.container_for(source.facts)}.part"
        spans = [(chunk.first, chunk.count) for chunk in plan.chunks]
        names = [self._chunk_path(chunk.first, chunk.name).name for chunk in plan.chunks]
        listing, listed = encoder.chunk_list(names, spans, source.frames), f"chunks.{self._token}.txt"
        await asyncio.to_thread((self.work / listed).write_text, listing, "utf-8")
        score = sum(plan.expected) / len(plan.expected) if plan.expected else None
        assert plan.cq is not None and job.source_sha1 is not None
        comment = comment_for(job.source_sha1, plan.cq, score, source.facts.comment)
        cmd = encoder.mux(self.tools, listed, source.path, target, source.facts, source.frames, comment)
        try:
            _, said = await run_tool(cmd, cwd=self.work)
        except ToolFailed as exc:
            if isinstance(exc, ToolStalled):
                await self._still_there(exc, source.path)
            raise TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, f"合并失败: {exc}") from exc
        if said:
            logger.info("transcode join warnings", job=job.id, said=said[:500])
        return target

    async def _check(self, job: TranscodeJob, source: Source, joined: Path) -> TranscodeJob:
        """帧数、时长、音轨、字幕、章节与原档一致, 从头解到尾没有错误, 画质与试转时相当."""
        plan = plan_of(job)
        self.progress.enter(Stage.CHECKING, total=source.frames.total)
        try:
            facts = await read_facts(self.tools.ffprobe, joined)
            frames = await read_frames(self.tools.ffprobe, joined, facts)
        except Unreadable as exc:
            raise TranscodeTrouble(TranscodeProblem.MISMATCH, f"转好的文件读不出: {exc}") from exc
        if differences := _differences(source, facts, frames):
            raise TranscodeTrouble(TranscodeProblem.MISMATCH, "转好的文件与原档对不上: " + "; ".join(differences))
        mp4 = "mp4" in facts.container.split(",")
        cmd = encoder.decode(self.tools, joined, hardware_decode=self.config.hardware_decode, mp4=mp4)

        def note(line: str) -> bool:
            if (frame := encoder.frame_in(line)) is None or frame == self.progress.done:
                return False
            self.progress.reach(frame)
            return True

        try:
            _, said = await run_tool(cmd, on_line=note)
        except ToolFailed as exc:
            said = str(exc)
        if said:
            raise TranscodeTrouble(TranscodeProblem.MISMATCH, f"转好的文件解码时有错误: {said[:300]}")
        scores: list[float] = []
        for first, count in self.check_windows(source):
            scene = Scene(joined, facts.video.index, frames.cut(first))
            scores.append(await self.score(scene, source, (first, count)))
        if any(got < wanted - _SLACK for got, wanted in zip(scores, plan.expected, strict=True)):
            got, wanted = (" / ".join(f"{score:.1f}" for score in row) for row in (scores, plan.expected))
            raise TranscodeTrouble(TranscodeProblem.LOW_QUALITY, f"整部转完后的画质分是 {got}, 试转时是 {wanted}")
        return await self._save(job, plan.model_copy(update={"result": facts, "scores": scores}))

    async def _place_subtitles(self, job: TranscodeJob, source: Path, target: Path) -> tuple[TranscodeJob, list[Path]]:
        """原档旁边的外挂字幕先放过去, 已有的不覆盖. 原档的文件夹可能在网络盘上.

        每一个复制之前先记进 ``plan.extras``: 复制完、成片没放好就断了的, 重做时凭它认回是本件放的.
        """
        await asyncio.to_thread(_prepare, target)
        extras: list[Path] = []
        for path in await within(partial(_subtitles, source), path=source):
            copy = target.with_name(path.name)
            recorded = str(copy) in plan_of(job).extras
            if copy.exists():  # 原来就有的不覆盖, 也不算本件的
                if recorded and await asyncio.to_thread(_size, copy) == await asyncio.to_thread(_size, path):
                    extras.append(copy)  # 上一次放到一半的
                continue
            if not recorded:
                plan = plan_of(job)
                job = await self._save(job, plan.model_copy(update={"extras": [*plan.extras, str(copy)]}))
            part = copy.with_name(f".{copy.name}.{self._token}{PART_SUFFIX}")
            await progressing(partial(_copy, path, copy, part), patience=_READ_PATIENCE_S, path=path)
            extras.append(copy)
        return job, extras

    def _window(self, facts: MediaFacts) -> int:
        return max(round(float(facts.video.fps) * self.window_s), 1)

    def check_windows(self, source: Source) -> list[tuple[int, int]]:
        length = self._window(source.facts)
        return windows(source.frames.total, length, _CHECKS, between=True)

    # --- 放进输出文件夹 ---

    async def _place(self, job: TranscodeJob, source: Source, joined: Path, target: Path) -> TranscodeJob:
        self.progress.enter(Stage.PLACING)
        sha1 = await progressing(partial(sha1_of, joined), patience=_READ_PATIENCE_S, path=joined)
        size = (await asyncio.to_thread(joined.stat)).st_size
        job, extras = await self._place_subtitles(job, source.path, target)
        sizes = {str(path): (await asyncio.to_thread(path.stat)).st_size for path in extras}
        await asyncio.to_thread(_flush, joined)
        await asyncio.to_thread(fsops.staged_move, joined, target)
        assert job.id is not None
        plan = plan_of(job).model_copy(update={"extras": [str(path) for path in extras], "extra_sizes": sizes})
        return await self.repo.change_transcode_job(
            job.id,
            plan=plan.model_dump(mode="json"),
            step=TranscodeStep.PLACED,
            output=str(target),
            output_size=size,
            output_sha1=sha1.upper(),
        )


def suitable(facts: MediaFacts) -> None:
    """这个文件能不能转. 不能的抛 ``TranscodeTrouble``."""
    if MARK in facts.comment:
        raise TranscodeTrouble(TranscodeProblem.ALREADY_TRANSCODED, "这个文件就是本程序转出来的, 不是原档")
    video = facts.video
    reasons = {
        "隔行扫描的视频": video.interlaced,
        "带旋转标记的视频": video.rotated,
        "杜比视界的视频": video.dolby_vision,
        "宽高是单数的视频": bool(video.width % 2 or video.height % 2),
    }
    if found := [name for name, hit in reasons.items() if hit]:
        raise TranscodeTrouble(TranscodeProblem.UNSUPPORTED, f"还不能转{'、'.join(found)}")


def _differences(source: Source, facts: MediaFacts, frames: Frames) -> list[str]:
    old, new = source.facts, facts
    rows: list[tuple[str, object, object]] = [
        ("帧数", source.frames.total, frames.total),
        ("分辨率", f"{old.video.width}×{old.video.height}", f"{new.video.width}×{new.video.height}"),
        ("音轨", old.audio, new.audio),
        ("字幕", len(old.subtitles), len(new.subtitles)),
        ("章节", old.chapters, new.chapters),
        ("封面", len(old.covers), len(new.covers)),
        ("附件", old.attachments, new.attachments),
        ("HDR 标记", old.video.transfer if old.video.hdr else "", new.video.transfer if new.video.hdr else ""),
    ]
    said = [f"{name}原来是 {before}, 现在是 {after}" for name, before, after in rows if before != after]
    seconds, now = float(source.frames.seconds), float(frames.seconds)
    if abs(seconds - now) > _DURATION_SLACK_S:
        said.append(f"画面原来有 {seconds:.1f} 秒, 现在是 {now:.1f} 秒")
    if old.duration - new.duration > _DURATION_SLACK_S:
        said.append(f"时长原来是 {old.duration:.1f} 秒, 现在是 {new.duration:.1f} 秒")
    return said


def _sweep(work: Path, kept: set[str]) -> None:
    """(同步) 删掉以前几次留下的临时文件, 只留编好的各段. 放下的进程还开着的删不掉, 下次再删."""
    for path in work.iterdir():
        if path.name not in kept and path.is_file():
            with suppress(OSError):
                path.unlink()


def _flush(path: Path) -> None:
    """(同步) 把文件内容真正写到硬盘."""
    with path.open("rb+") as handle:
        os.fsync(handle.fileno())


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _prepare(target: Path) -> None:
    """(同步)"""
    if target.exists():
        raise TranscodeTrouble(TranscodeProblem.TARGET_TAKEN, f"{target} 已经有了, 没有覆盖")
    target.parent.mkdir(parents=True, exist_ok=True)


def _subtitles(source: Path) -> list[Path]:
    """(同步) 原档旁边与它同名的字幕."""
    return [
        path
        for path in sorted(source.parent.iterdir())
        if path.suffix.lower() in SIDE_SUBTITLES and path.name.startswith(f"{source.stem}.") and path.is_file()
    ]


def _copy(path: Path, copy: Path, part: Path, _stop: threading.Event, step: Callable[[], None]) -> None:
    """(同步)"""
    fsops.staged_copy(path, copy, part=part, on_chunk=step)
