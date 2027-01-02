"""读取视频实际画面大小、帧率与片长: 只解析容器头, 不解码画面."""

from __future__ import annotations

import io
import math
import re
from collections.abc import Buffer
from pathlib import Path
from typing import BinaryIO

import structlog
from pymediainfo import MediaInfo

from .. import task_issues  # (fork)
from ..concurrency import stall  # (fork, Q425)
from ..library.rules import POINTER_EXTENSIONS
from ..parsing import VideoSize
from ..utils.threads import existing_disk_path, read_in_thread

logger = structlog.get_logger()

# MediaInfo 的解析速度 (0 至 1). 0 只读容器头: 实测 mp4 (含 moov 在尾部) 与 mkv 约读取数百 KB,
# 且已能取得宽高; 提高该值会让 MediaInfo 继续读取数十 MB 以上去统计码率与时长, 对 NAS 无益.
_PARSE_SPEED = 0.0

# MPEG-TS 没有容器头, MediaInfo 不论解析速度都会顺序读完整个文件; 画面参数在开头的码流里,
# 因此只给它看文件前段. 实测 1080p 码流 2 MB 即可读出宽高.
_TRANSPORT_STREAM_SUFFIXES = frozenset({".ts", ".m2ts", ".mts", ".m2t", ".tp", ".trp"})
_TRANSPORT_STREAM_READ_CAP = 8 * 1024 * 1024

#: 这些扩展名的容器 (传输流 / 节目流) 没有可信的整段时长: 补读任务按扩展名预先跳过, 不去读盘.
UNTRUSTED_DURATION_SUFFIXES = _TRANSPORT_STREAM_SUFFIXES | frozenset({".mpg", ".mpeg", ".vob", ".m2v"})


class _HeadReader(io.RawIOBase):
    """把文件截成前 ``cap`` 字节的只读视图: 读到 cap 即 EOF, 从末尾定位与报告的大小都按 ``min(cap, 实际大小)`` 计算."""

    def __init__(self, raw: BinaryIO, cap: int) -> None:
        super().__init__()
        self._raw = raw
        here = raw.tell()
        actual = raw.seek(0, io.SEEK_END)
        raw.seek(here)
        self._cap = min(cap, actual)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._raw.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._raw.tell(), io.SEEK_END: self._cap}[whence]
        return self._raw.seek(min(max(base + offset, 0), self._cap))

    def readinto(self, buffer: Buffer, /) -> int:
        view = memoryview(buffer).cast("B")
        size = min(len(view), self._cap - self._raw.tell())
        if size <= 0:
            return 0
        data = self._raw.read(size)
        view[: len(data)] = data
        return len(data)


def _frame_rate(raw: object) -> float | None:
    """MediaInfo 给出数字字符串或数值; 缺失或不可解析为 None."""
    if isinstance(raw, int | float | str):
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) and value > 0 else None
    return None


def _duration_seconds(raw: object) -> float | None:
    """General 轨的时长是毫秒 (数字或数字字符串); 缺失或不可解析为 None."""
    value = _frame_rate(raw)
    return None if value is None else value / 1000


# 没有容器头的格式: 时长是 MediaInfo 按码率估的 (或只读了开头一段), 不代表整段, 一律不取. 按 General 轨的格式判断, 不看后缀.
_UNTRUSTED_DURATION_FORMATS = frozenset({"mpeg-ts", "mpeg-ps", "bdav", "mpeg video", "mpeg audio"})
_CROSS_CHECK_TOLERANCE_SECONDS = 5.0
_CROSS_CHECK_TOLERANCE_RATIO = 0.05


def _container_duration(general: object, video: object) -> float | None:
    """General 轨的容器时长 (秒); 格式不可信, 或与视频轨自己的时长明显对不上时为 None."""
    if general is None:
        return None
    container_format = getattr(general, "format", None)
    if isinstance(container_format, str) and container_format.strip().casefold() in _UNTRUSTED_DURATION_FORMATS:
        return None
    duration = _duration_seconds(getattr(general, "duration", None))
    if duration is None:
        return None
    track = _duration_seconds(getattr(video, "duration", None))
    if track is not None and abs(track - duration) > max(
        _CROSS_CHECK_TOLERANCE_SECONDS, duration * _CROSS_CHECK_TOLERANCE_RATIO
    ):
        return None
    return duration


@read_in_thread  # (fork, Q425)
def probe_video_size(path: Path) -> VideoSize | None:
    """读取失败、没有视频轨、宽高无效、指针文件 (``.strm``) 均返回 None, 不抛出."""
    if path.suffix.lower() in POINTER_EXTENSIONS:
        return None
    try:
        disk = existing_disk_path.sync(path)
        if disk is None:
            logger.debug("video probe skipped: file missing", path=str(path))
            return None
        if disk.suffix.lower() in _TRANSPORT_STREAM_SUFFIXES:
            try:
                raw = disk.open("rb")
            except OSError:
                logger.debug("video probe: cannot open file", path=str(path), exc_info=True)
                return None
            with raw:
                head = _HeadReader(raw, _TRANSPORT_STREAM_READ_CAP)
                info = MediaInfo.parse(head, parse_speed=_PARSE_SPEED)
        else:
            info = MediaInfo.parse(str(disk), parse_speed=_PARSE_SPEED)
        tracks = info.video_tracks
        general = info.general_tracks
    except Exception as exc:
        task_issues.warn("读视频信息", path.name, exc)
        # 文件缺失 / 打不开 / 没有视频轨都已按 debug 处理; 走到这里多半是 libmediainfo 加载或解析本身出错, 所有视频都会读不出.
        logger.warning("video probe failed", path=str(path), exc_info=True)
        return None
    if not tracks:
        logger.debug("video probe: no video track", path=str(path))
        return None
    width, height = tracks[0].width, tracks[0].height
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        logger.debug("video probe: invalid size", path=str(path), width=width, height=height)
        return None
    duration = _container_duration(general[0] if general else None, tracks[0])
    return VideoSize(width=width, height=height, frame_rate=_frame_rate(tracks[0].frame_rate), duration=duration)


_REPORT_PATH = re.compile(r"^(Complete name\s*: ).*$", re.MULTILINE)
_WHOLE_FILE_FACTS = re.compile(r"^(?:File size|Duration|Overall bit rate|Stream size)\b.*\n", re.MULTILINE)


@stall.watching  # (fork, Q425)
def media_report(path: Path, shown: str) -> str | None:
    """(fork) (同步) MediaInfo 的文字报告 (编码、码率、帧率、音轨、字幕等), 用于随文件保存. ``shown`` 代替报告里的本机路径.

    没有容器头的格式只读开头一段, 报告里不含整个文件才算得出的几项. 读不出返回 ``None``.
    """
    head_only = path.suffix.lower() in UNTRUSTED_DURATION_SUFFIXES
    try:
        with path.open("rb") as raw:
            source = _HeadReader(raw, _TRANSPORT_STREAM_READ_CAP) if head_only else str(path)
            text = MediaInfo.parse(source, output="", full=False)
    except (OSError, RuntimeError, ValueError) as exc:
        task_issues.warn("生成 MediaInfo 报告", path.name, exc)
        logger.warning("media report failed", path=str(path), exc_info=True)
        return None
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    if not text:
        return None
    if head_only:
        text = _WHOLE_FILE_FACTS.sub("", f"{text}\n").strip()
    text, named = _REPORT_PATH.subn(lambda found: f"{found[1]}{shown}", text)
    return text if named else f"{shown}\n{text}"


def mediainfo_xml(path: Path) -> str | None:
    """(fork) (同步) MediaInfo 的 XML 全量报告 (``-mediainfo.xml`` 的格式); 读不出返回 ``None``."""
    try:
        text = MediaInfo.parse(str(path), output="XML", full=True)
    except (OSError, RuntimeError, ValueError) as exc:
        task_issues.warn("生成 MediaInfo XML", path.name, exc)
        logger.warning("media info xml failed", path=str(path), exc_info=True)
        return None
    return text.strip() + "\n" if isinstance(text, str) and text.strip() else None
