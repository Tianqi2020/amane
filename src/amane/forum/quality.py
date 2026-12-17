"""帖子标题里的清晰度标记 -> ``ForumQuality`` (纯函数, 只看标题文字).

论坛标题里清晰度的写法五花八门 (``4K`` / ``4K_60FPS`` / ``2160P`` / ``UHD`` / ``1080P60`` / ``1080P_60FPS`` / ``FHD`` / ``1920x1080`` / ``60帧`` ...), 所以按「分辨率」与「是否 60 帧」分开认, 再合成:

- 分辨率: 标题里出现的最高的那个 (同时写了 4K 和 1080P 的当 4K). 认 ``4K`` / ``2160p`` / ``UHD`` / ``3840x2160``; ``1080p`` / ``1080i`` / ``FHD`` / ``FullHD`` / ``全高清`` / ``1920x1080``; ``720p`` / ``1280x720``.
  ``1080`` / ``720`` 不带 ``p`` 的裸数字不认 (番号里常有 ``SSNI-720`` 这种).
- 60 帧: ``60fps`` / ``60 fps`` / ``60帧`` / ``1080p60`` / ``_60p``; 只写 30fps 或没写算普通.
- 没有分辨率标记 = ``UNKNOWN`` (只写了 60fps 也是未知: 不知道分辨率没法排).

标记两侧不能是英文字母或数字 (下划线、横线、空格、汉字都算分隔), 免得 ``4K`` 匹配到别的词里.
"""

from __future__ import annotations

import re

from ..enums import ForumQuality

_B = r"(?<![0-9a-z])"
_E = r"(?![0-9a-z])"
_P = r"(?![a-z])"
"""``1080p60`` 这种分辨率后面直接跟帧率数字的写法: 后面只排除字母."""

_RES_4K = re.compile(rf"{_B}(?:4k|uhd|ultra\s*hd){_E}|{_B}2160[pi]{_P}|{_B}\d{{3,4}}\s*[x×]\s*2160{_E}", re.IGNORECASE)
_RES_1080 = re.compile(
    rf"{_B}(?:fhd|full\s*hd){_E}|{_B}1080[pi]{_P}|{_B}\d{{3,4}}\s*[x×]\s*1080{_E}|全高清", re.IGNORECASE
)
_RES_720 = re.compile(rf"{_B}720[pi]{_P}|{_B}\d{{3,4}}\s*[x×]\s*720{_E}", re.IGNORECASE)
_FPS_60 = re.compile(
    rf"{_B}60\s*fps{_E}|60\s*帧|{_B}(?:2160|1080|720)[pi]\s*60{_E}|{_B}60p{_E}|{_B}60\s*hz{_E}", re.IGNORECASE
)

_TABLE: dict[tuple[str, bool], ForumQuality] = {
    ("4k", True): ForumQuality.Q4K_60FPS,
    ("4k", False): ForumQuality.Q4K,
    ("1080", True): ForumQuality.Q1080P_60FPS,
    ("1080", False): ForumQuality.Q1080P,
    ("720", True): ForumQuality.Q720P_60FPS,
    ("720", False): ForumQuality.Q720P,
}


def parse_quality(title: str | None) -> ForumQuality:
    """帖子标题的清晰度; 标题为空或没有分辨率标记为 ``UNKNOWN``."""
    if not title:
        return ForumQuality.UNKNOWN
    if _RES_4K.search(title):
        resolution = "4k"
    elif _RES_1080.search(title):
        resolution = "1080"
    elif _RES_720.search(title):
        resolution = "720"
    else:
        return ForumQuality.UNKNOWN
    return _TABLE[(resolution, bool(_FPS_60.search(title)))]
