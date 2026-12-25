"""(fork) 预告片网址的清晰度档位 (用户 12-09: 预告片取最高码率那一份).

只从网址的文件名看: DMM 的档位后缀, 或 ``1080p`` 这类写法. 看不出的返回 ``None``, 不猜, 不联网探测.

DMM 档位从低到高 ``sm`` < ``dm`` < ``dmb`` < ``mhb`` < ``hhb`` < ``hhbs`` < ``4k`` < ``4ks``; 依据是已下载过的预告片按档位的
体积中位数 (``hhbs`` 与 ``hhb`` 没有同一部片可比, 按 ``4ks`` 大于 ``4k`` 的同一写法排在前). 数值是和 ``1080p`` 写法放在一起排序用的
约等线数, 只表示先后.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

__all__ = ["DMM_WIDE_TIERS", "best_first", "trailer_quality"]

_DMM_TIERS = {"sm": 240, "dm": 360, "dmb": 480, "mhb": 720, "hhb": 1080, "hhbs": 1081, "4k": 2160, "4ks": 2161}
#: ``{cid}_{档}_w.mp4`` 这种写法里见过的档位, 从高到低.
DMM_WIDE_TIERS = ("mhb", "dmb", "dm", "sm")

#: 看不出档位的按 720 线与 480 线之间排: 官方站的正片预告常常看不出, 不能让 ``sm`` 这种小样压过它.
_UNKNOWN = 600

# ``abc00001hhb.mp4`` / ``abc00001_mhb_w.mp4``: 档位紧跟在数字或下划线后面, 后面可带画幅标记 (``_w`` 宽屏, ``_s`` 4:3).
_DMM_NAME = re.compile(r"(?:\d|_)(4ks|4k|hhbs|hhb|mhb|dmb|dm|sm)(?:_[wsn])?\.mp4$")
_LINES_NAME = re.compile(r"(?<![a-z0-9])(2160|1440|1080|720|576|480|360|240)p(?![a-z0-9])")


def trailer_quality(url: str) -> int | None:
    name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
    if found := _DMM_NAME.search(name):
        return _DMM_TIERS[found[1]]
    if found := _LINES_NAME.search(name):
        return int(found[1])
    return None


def best_first(urls: Iterable[str]) -> list[str]:
    """清晰度从高到低; 看不出的排在 720 线以上的后面, 更低档的前面. 同档的和看不出的都保持原来的先后."""
    return sorted(urls, key=lambda url: -(trailer_quality(url) or _UNKNOWN))
