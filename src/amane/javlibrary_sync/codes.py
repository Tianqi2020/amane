"""番号比对键与站内编号提取 (无第三方依赖: 数据库层也用它, 不能牵出爬虫包)."""

from __future__ import annotations

import re

_VIDEO_CODE_QUERY = re.compile(r"[?&]v=([0-9A-Za-z]+)")
_VIDEO_CODE_PATH = re.compile(r"(?:^|/)(jav[0-9a-z]+)\.html?(?:$|[?#])", re.IGNORECASE)


def number_key(number: str) -> str:
    """番号的比对键: 去空白、大写 (片库的番号大小写不敏感)."""
    return number.strip().upper()


def video_code_from_url(url: str) -> str | None:
    """站内编号: 兼容 ``?v=<编号>`` 与 ``/<编号>.html`` / ``./<编号>.html`` 两种地址."""
    match = _VIDEO_CODE_QUERY.search(url)
    if match:
        return match.group(1)
    match = _VIDEO_CODE_PATH.search(url)
    return match.group(1) if match else None
