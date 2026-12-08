"""读取视频实际画面大小与帧率: 只解析容器头, 不解码画面."""

from __future__ import annotations

import math
from pathlib import Path

import structlog
from pymediainfo import MediaInfo

from ..library.rules import POINTER_EXTENSIONS
from ..parsing import VideoSize
from ..utils.threads import existing_disk_path, in_thread

logger = structlog.get_logger()

# MediaInfo 的解析速度 (0 至 1). 0 只读容器头: 实测 mp4 (含 moov 在尾部) 与 mkv 约读取数百 KB,
# 且已能取得宽高; 提高该值会让 MediaInfo 继续读取数十 MB 以上去统计码率与时长, 对 NAS 无益.
_PARSE_SPEED = 0.0


def _frame_rate(raw: object) -> float | None:
    """MediaInfo 给出数字字符串或数值; 缺失或不可解析为 None."""
    if isinstance(raw, int | float | str):
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) and value > 0 else None
    return None


@in_thread
def probe_video_size(path: Path) -> VideoSize | None:
    """读取失败、没有视频轨、宽高无效、指针文件 (``.strm``) 均返回 None, 不抛出."""
    if path.suffix.lower() in POINTER_EXTENSIONS:
        return None
    try:
        disk = existing_disk_path.sync(path)
        if disk is None:
            logger.debug("video probe skipped: file missing", path=str(path))
            return None
        tracks = MediaInfo.parse(str(disk), parse_speed=_PARSE_SPEED).video_tracks
    except Exception:
        logger.debug("video probe failed", path=str(path), exc_info=True)
        return None
    if not tracks:
        logger.debug("video probe: no video track", path=str(path))
        return None
    width, height = tracks[0].width, tracks[0].height
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        logger.debug("video probe: invalid size", path=str(path), width=width, height=height)
        return None
    return VideoSize(width=width, height=height, frame_rate=_frame_rate(tracks[0].frame_rate))
