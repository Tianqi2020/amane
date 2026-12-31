"""用 ffprobe 读出视频的信息与每一帧的时间."""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

from ..concurrency.detached import Stalled
from .process import ToolFailed, ToolStalled, run_tool

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_MICRO = 1_000_000
_HEADER_PATIENCE_S = 600.0
"""读文件头最多多久."""
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})


class Unreadable(Exception):
    """读不出视频信息, 或没有画面."""


class VideoFacts(BaseModel):
    index: int
    """在文件里是第几条流."""
    codec: str
    width: int
    height: int
    pix_fmt: str = ""
    frame_rate: str
    """分数, 如 ``30000/1001``."""
    time_base: str
    interlaced: bool = False
    rotated: bool = False
    dolby_vision: bool = False
    transfer: str = ""

    @property
    def fps(self) -> Fraction:
        return Fraction(self.frame_rate)

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def hdr(self) -> bool:
        return self.transfer in HDR_TRANSFERS


class MediaFacts(BaseModel):
    """一个视频文件的概况."""

    size: int
    duration: float
    start: float = 0.0
    """文件开始的时间; ffmpeg 的 ``-ss`` 从这里算起."""
    container: str = ""
    video: VideoFacts
    audio: list[str] = Field(default_factory=list)
    """各条音轨的编码."""
    subtitles: list[str] = Field(default_factory=list)
    covers: list[int] = Field(default_factory=list)
    """内嵌封面图各是第几条流."""
    attachments: int = 0
    chapters: int = 0
    comment: str = ""
    writer: str = ""
    """写着编码程序的几处标签."""

    @property
    def bitrate(self) -> float:
        """整个文件的平均码率 (bit/s)."""
        return self.size * 8 / self.duration if self.duration > 0 else 0.0


class _Disposition(BaseModel):
    attached_pic: int = 0


class _SideData(BaseModel):
    side_data_type: str = ""
    rotation: float = 0


class _Stream(BaseModel):
    index: int
    codec_type: str = ""
    codec_name: str = "unknown"
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    r_frame_rate: str = "0/0"
    avg_frame_rate: str = "0/0"
    time_base: str = "0/1"
    field_order: str = ""
    color_transfer: str = ""
    disposition: _Disposition = _Disposition()
    side_data_list: list[_SideData] = Field(default_factory=list)
    tags: dict[str, str] = Field(default_factory=dict)


class _Format(BaseModel):
    format_name: str = ""
    start_time: float = 0.0
    duration: float = 0.0
    size: int = 0
    tags: dict[str, str] = Field(default_factory=dict)


class _Chapter(BaseModel):
    id: int


class _Report(BaseModel):
    streams: list[_Stream] = Field(default_factory=list)
    format: _Format = _Format()
    chapters: list[_Chapter] = Field(default_factory=list)


def _rate(text: str) -> Fraction | None:
    try:
        value = Fraction(text)
    except ValueError, ZeroDivisionError:
        return None
    return value if value > 0 else None


def parse_report(text: str) -> MediaFacts:
    """``ffprobe -show_streams -show_format -show_chapters -of json`` 的输出."""
    try:
        report = _Report.model_validate_json(text)
    except ValidationError as exc:
        raise Unreadable("ffprobe 的回答认不出") from exc
    tags = {key.lower(): value for key, value in report.format.tags.items()}
    pictures = [item for item in report.streams if item.codec_type == "video"]
    videos = [item for item in pictures if not item.disposition.attached_pic]
    if not videos:
        raise Unreadable("文件里没有视频")
    video = videos[0]
    rate = _rate(video.avg_frame_rate) or _rate(video.r_frame_rate)
    if not video.width or not video.height or rate is None:
        raise Unreadable("读不出画面大小或帧率")
    kinds = {item.side_data_type for item in video.side_data_list}
    return MediaFacts(
        size=report.format.size,
        duration=report.format.duration,
        start=report.format.start_time,
        container=report.format.format_name,
        video=VideoFacts(
            index=video.index,
            codec=video.codec_name,
            width=video.width,
            height=video.height,
            pix_fmt=video.pix_fmt,
            frame_rate=str(rate),
            time_base=video.time_base,
            interlaced=video.field_order in ("tt", "bb", "tb", "bt"),
            rotated=any(item.rotation % 360 for item in video.side_data_list),
            dolby_vision=any("DOVI" in kind for kind in kinds),
            transfer=video.color_transfer,
        ),
        audio=[item.codec_name for item in report.streams if item.codec_type == "audio"],
        subtitles=[item.codec_name for item in report.streams if item.codec_type == "subtitle"],
        covers=[item.index for item in pictures if item.disposition.attached_pic],
        attachments=sum(item.codec_type == "attachment" for item in report.streams),
        chapters=len(report.chapters),
        comment=tags.get("comment", ""),
        writer=" ".join(filter(None, (tags.get("encoder"), video.tags.get("encoder"), video.tags.get("ENCODER")))),
    )


async def read_facts(ffprobe: Path, path: Path) -> MediaFacts:
    cmd = [ffprobe, "-v", "error", "-show_streams", "-show_format", "-show_chapters", "-of", "json", path]
    try:
        text, _ = await run_tool(cmd, patience=_HEADER_PATIENCE_S)
    except ToolStalled as exc:
        raise Stalled(path) from exc
    except ToolFailed as exc:
        raise Unreadable(str(exc)) from exc
    return parse_report(text)


@dataclass(frozen=True, slots=True)
class Frames:
    """按播放次序的每一帧的时间. 分段以帧为单位, 段与段之间不多不少."""

    times: Sequence[int]
    """各帧的时间, 单位 ``unit`` 秒."""
    unit: Fraction
    start: Fraction
    """文件开始的时间 (秒)."""
    rate: Fraction | None
    """固定帧率; 空 = 帧率不固定, 分段时保留原来的时间."""
    known: bool = True
    """文件里写明了每一帧的时间; 假的按平均帧率推算 (如 AVI)."""
    size: int = 0
    """画面一共占多少字节, 其余是声音等."""

    @property
    def total(self) -> int:
        return len(self.times)

    @property
    def offset(self) -> Fraction:
        """第一帧比文件开始晚多少秒."""
        return self.times[0] * self.unit - self.start

    @property
    def seconds(self) -> Fraction:
        """从第一帧到最后一帧结束."""
        if self.rate is not None:
            return self.total / self.rate
        last = self.times[-1] - self.times[0]
        return last * self.unit * Fraction(self.total, max(self.total - 1, 1))

    def played(self, index: int) -> Fraction:
        """第一帧开始以后, 播到第 ``index`` 帧用了多少秒 (精确到微秒)."""
        if index >= self.total:
            at = self.seconds
        elif self.rate is not None:
            at = index / self.rate
        else:
            at = (self.times[index] - self.times[0]) * self.unit
        return Fraction(round(at * _MICRO), _MICRO)

    def cut(self, index: int) -> Fraction:
        """第 ``index`` 帧与它前一帧正中间的时间, 从文件开始算起 (秒, 进到微秒).

        只进不舍: 时间单位是一帧时 (30 帧的文件记 1/30), 正中间正是半格, ``-ss`` 把它换回格数时
        舍掉不到一微秒就落到前一帧.
        """
        if index <= 0:
            return Fraction(0)
        if index >= self.total:
            return self.offset + self.seconds
        middle = Fraction(self.times[index - 1] + self.times[index], 2) * self.unit - self.start
        return Fraction(ceil(middle * _MICRO), _MICRO)

    def at(self, seconds: float) -> int:
        """这一刻附近的帧."""
        rate = self.rate or Fraction(self.total) / self.seconds
        return min(max(round(seconds * rate), 0), self.total)


def _steady(times: Sequence[int], unit: Fraction, rate: Fraction) -> bool:
    """每一帧都落在固定帧率的位置上, 误差不到四分之一帧."""
    first, step = times[0], 1 / (rate * unit)
    num, den = step.numerator, step.denominator
    allowed = num / 4
    return all(abs((time - first) * den - index * num) <= allowed for index, time in enumerate(times))


def frames_of(times: Sequence[int], facts: MediaFacts, size: int = 0) -> Frames:
    unit = Fraction(facts.video.time_base)
    rate = next((rate for rate in _candidates(facts) if _steady(times, unit, rate)), None)
    return Frames(times, unit, Fraction(round(facts.start * _MICRO), _MICRO), rate, size=size)


async def read_frames(ffprobe: Path, path: Path, facts: MediaFacts) -> Frames:
    """要读完整个文件."""
    times: array[int] = array("q")
    unknown = size = 0

    def note(line: str) -> bool:
        nonlocal unknown, size
        time, length, flags, *_ = f"{line},,".split(",")
        if length.isdigit():
            size += int(length)
        if "D" in flags:  # 剪辑表里去掉的, 不播放
            return True
        if time in ("N/A", ""):
            unknown += 1
        else:
            times.append(int(time))
        return True

    video = facts.video
    cmd = [ffprobe, "-v", "error", "-select_streams", str(video.index)]
    cmd += ["-show_entries", "packet=pts,size,flags", "-of", "csv=p=0", path]
    try:
        await run_tool(cmd, on_line=note)
    except ToolStalled as exc:
        raise Stalled(path) from exc
    except ToolFailed as exc:
        raise Unreadable(str(exc)) from exc
    total = len(times) + unknown
    if not total:
        raise Unreadable("文件里没有画面")
    if unknown:
        unit = 1 / video.fps
        return Frames(range(total), unit, Fraction(0), video.fps, known=False, size=size)
    return frames_of(array("q", sorted(times)), facts, size)


def _candidates(facts: MediaFacts) -> list[Fraction]:
    """标明的帧率; 平均帧率有时因为首尾几帧差一点, 再试常见的几种."""
    marked = facts.video.fps
    common = [Fraction(n, d) for n in (24000, 30000, 48000, 60000, 120000) for d in (1000, 1001)]
    close = [rate for rate in (*common, Fraction(25), Fraction(50)) if abs(rate - marked) / marked < Fraction(1, 500)]
    return [marked, *sorted(close, key=lambda rate: abs(rate - marked))]
