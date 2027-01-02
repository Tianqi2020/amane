"""(fork, Q477) 拥有判定的改动不改默认视频扩展名: 否则 115 整理分类与本地扫描跟着变 (12-31 合并审核定 mts / m2t / mxf 先不算视频)."""

from __future__ import annotations

from amane.config.manager import Cloud115Config, WatcherConfig
from amane.library.rules import MEDIA_EXTENSIONS

_LOCAL = {".mp4", ".mkv", ".avi", ".wmv", ".flv", ".mov", ".ts", ".iso", ".strm"}


def test_local_scan_extensions() -> None:
    assert set(WatcherConfig().media_extensions) == _LOCAL
    assert set(MEDIA_EXTENSIONS) == _LOCAL


def test_cloud115_extensions_leave_out_camera_streams() -> None:
    assert {".mts", ".m2t", ".mxf"} & set(Cloud115Config().video_extensions) == set()
