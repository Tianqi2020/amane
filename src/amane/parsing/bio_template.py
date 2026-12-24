"""(fork) 认出没有内容的人物简介: 站点的空白模板 (TMDB 上「生日、三围一栏一栏, Biography: No biography is available yet」), 或只有身材数据的几栏.

生日与身材另有字段, 这种「简介」当没有; 有一句正文的不动."""

from __future__ import annotations

import re

_NO_BIOGRAPHY = re.compile(r"\bno biography is available\b", re.IGNORECASE)
_BODY_LABEL = re.compile(
    r"\b(?:Measurements|Cup|Height|Weight|Shoe Size|(?:Hair|Eye) (?:Length|Color)(?:\(s\))?)\s*:", re.IGNORECASE
)
_VALUE_WORDS = 4
"""一栏的值最多几个词; 更长的是栏目后面接着的正文."""


def _body_only(text: str) -> bool:
    """以 ``Measurements:`` 开头, 通篇是「栏目: 值」, 值里没有句子."""
    head, *values = _BODY_LABEL.split(text)
    if head.strip() or not text.lstrip().lower().startswith("measurements"):
        return False
    return all(len(value.split()) <= _VALUE_WORDS and not re.search(r"[.!。！](?!\d)", value) for value in values)


def drop_empty_bio(text: str | None) -> str | None:
    """空白模板与只有身材数据的返回 ``None``, 其余原样."""
    if text and (_NO_BIOGRAPHY.search(text) or _body_only(text)):
        return None
    return text
