"""(fork) 认出没有内容的人物简介: 站点的空白模板 (TMDB 上「生日、三围一栏一栏, Biography: No biography is available yet」), 或只有一行身材数据.

生日与身材另有字段, 这种「简介」当没有; 有一句正文的不动."""

from __future__ import annotations

import re

_NO_BIOGRAPHY = re.compile(r"\bno biography is available\b", re.IGNORECASE)
_BODY_LINE = re.compile(r"\s*Measurements\s*:[^\n.!?。！？]*(?:\?[^\n.!?。！？]*)*\s*", re.IGNORECASE)


def drop_empty_bio(text: str | None) -> str | None:
    """空白模板与只有一行身材数据的返回 ``None``, 其余原样."""
    if text and (_NO_BIOGRAPHY.search(text) or _BODY_LINE.fullmatch(text)):
        return None
    return text
