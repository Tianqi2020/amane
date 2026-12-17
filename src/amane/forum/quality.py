"""帖子标题里的清晰度标记 -> ``ForumQuality`` (纯函数, 只看标题文字).

论坛标题里清晰度的写法五花八门 (``4K`` / ``4K_60FPS`` / ``4K60FPS`` / ``2160P`` / ``UHD`` / ``HD1080P_60fps`` / ``FHD1080P`` / ``1080P60FPS`` / ``1920x1080`` / ``60帧`` / ``60幀`` ...),
所以按「分辨率」与「是否 60 帧」分开认, 再合成:

- 分辨率: 标题里出现的最高的那个 (同时写了 4K 和 1080P 的当 4K). 档位 8K / 4K / 1440P (含 2K) / 1080P / 720P.
  数字档 (``2160`` / ``1440`` / ``1080`` / ``720``) 必须带 ``p`` 或 ``i`` 才认 (番号里常有 ``SSNI-720`` 这种), 左边只排除数字 (``HD1080P`` / ``FHD1080P`` 的字母前缀放行),
  右边只排除字母 (``1080P60`` 后面直接跟帧率). ``4K`` / ``8K`` / ``2K`` 这种带字母的标记左边不能是字母数字 (``MP4KB`` 不算), 右边可以直接接数字 (``4K60FPS``) 或 ``HDR``.
  另认 ``UHD`` / ``Ultra HD`` (4K)、``FHD`` / ``Full HD`` / ``全高清`` (1080P)、``1920x1080`` 这类宽x高.
- 60 帧: ``60fps`` / ``60帧`` / ``60幀`` / ``60Hz`` / ``1080p60`` / ``4K60`` / ``60p``; 只写 30fps 或没写算普通.
- 没有分辨率标记 = ``UNKNOWN`` (只写了 60fps 也是未知: 不知道分辨率没法排).
"""

from __future__ import annotations

import re

from ..enums import ForumQuality

_I = re.IGNORECASE
_K = r"(?<![0-9a-z])(?:u?hd)?{n}k(?:(?![a-z])|(?=hdr|uhd))"
_NUM = r"(?<!\d){n}[pi](?![a-z])"
_WXH = r"(?<!\d)\d{{3,4}}\s*[x×]\s*{n}(?!\d)"

_RES_8K = re.compile(rf"{_K.format(n=8)}|{_NUM.format(n=4320)}|{_WXH.format(n=4320)}", _I)
_RES_4K = re.compile(
    rf"{_K.format(n=4)}|(?<![0-9a-z])(?:uhd|ultra\s*hd)(?![a-z])|{_NUM.format(n=2160)}|{_WXH.format(n=2160)}", _I
)
_RES_1440 = re.compile(rf"{_K.format(n=2)}|{_NUM.format(n=1440)}|{_WXH.format(n=1440)}", _I)
_RES_1080 = re.compile(
    rf"(?<![0-9a-z])(?:fhd|full\s*hd)(?![a-z])|{_NUM.format(n=1080)}|{_WXH.format(n=1080)}|全高清", _I
)
_RES_720 = re.compile(rf"{_NUM.format(n=720)}|{_WXH.format(n=720)}", _I)
_FPS_60 = re.compile(
    r"(?<!\d)60\s*fps|60\s*[帧幀]|(?<!\d)60\s*hz|(?<![0-9a-z])60p(?![a-z])"
    r"|(?<!\d)(?:4320|2160|1440|1080|720)[pi]\s*60(?!\d)|(?<![0-9a-z])[2-8]k[\s_-]*60(?!\d)",
    _I,
)

_LEVELS: tuple[tuple[re.Pattern[str], ForumQuality, ForumQuality], ...] = (
    (_RES_8K, ForumQuality.Q8K_60FPS, ForumQuality.Q8K),
    (_RES_4K, ForumQuality.Q4K_60FPS, ForumQuality.Q4K),
    (_RES_1440, ForumQuality.Q1440P_60FPS, ForumQuality.Q1440P),
    (_RES_1080, ForumQuality.Q1080P_60FPS, ForumQuality.Q1080P),
    (_RES_720, ForumQuality.Q720P_60FPS, ForumQuality.Q720P),
)


def parse_quality(title: str | None) -> ForumQuality:
    """帖子标题的清晰度; 标题为空或没有分辨率标记为 ``UNKNOWN``."""
    if not title:
        return ForumQuality.UNKNOWN
    for pattern, fps60, plain in _LEVELS:
        if pattern.search(title):
            return fps60 if _FPS_60.search(title) else plain
    return ForumQuality.UNKNOWN
