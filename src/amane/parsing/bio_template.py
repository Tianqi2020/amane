"""(fork) 认出没有内容的人物简介: 站点的空白模板 (TMDB 上「生日、三围一栏一栏, Biography: No biography is available yet」), 只有身材数据的几栏,
或只有名字、身高三围、日期.

生日与身材另有字段, 这种「简介」当没有; 有一句正文的不动."""

from __future__ import annotations

import re
import unicodedata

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


_FIGURES = re.compile(
    r"(?:19|20)\d\d\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"
    r"|\d{2,3}\s*(?:cm|kg)"
    r"|(?<![A-Za-z])[TBWH]\s*[:]?\s*\d{2,3}(?!\d)(?:\s*\(\s*[A-Z]\s*(?:カップ|cup)?\s*\))?"
    r"|(?<!\d)\d{2,3}\s*-\s*\d{2,3}\s*-\s*\d{2,3}(?!\d)"
    r"|(?<![A-Za-z])[A-K]\s*(?:カップ|-?cup(?![a-z]))",
    re.IGNORECASE,
)
_FIGURE_LABEL = re.compile(
    r"(?:(?:身長|身高)\s*[と・]?\s*(?:サイズ)?|体重|スリーサイズ|サイズ|三围|三圍|生年月日|誕生日|出生日期|生日|height|birthday|measurements)\s*[:]?",
    re.IGNORECASE,
)
_BETWEEN = re.compile(r"[\s]*[./|,、。;:()\[\]\-–—]+[\s]*|\n+")
_NAME_LIKE = re.compile(
    r"[一-龯々ぁ-ゖァ-ヺー]{1,8}(?:[ 　・][一-龯々ぁ-ゖァ-ヺー]{1,8})?|[A-Z][A-Za-z']*(?: [A-Z][A-Za-z']*){0,2}"
)
_NOT_A_NAME = re.compile(
    r"女優|女优|演員|演员|モデル|アイドル|歌手|デビュー|引退|所属|出身|出演|専属|名義|趣味|特技"
    r"|^[とはがをにでも]|(?:いる|した|する|です|ます)$"
)
"""像名字的长度但其实是话: 带身份经历的词, 助词开头或谓语结尾."""


def figures_only(text: str) -> bool:
    """除去身高三围与日期后至多剩一个名字 (「月見伊織. 156cm / 35 - 25 - 35. 1995-08-29」)."""
    rest, found = _FIGURES.subn("/", unicodedata.normalize("NFKC", text))
    if found < 2:  # 只有一栏 (「Height: 160cm」) 照原有口径保留
        return False
    words = [w for w in (piece.strip() for piece in _BETWEEN.split(_FIGURE_LABEL.sub("/", rest))) if w]
    return len(words) <= 1 and all(_NAME_LIKE.fullmatch(w) and not _NOT_A_NAME.search(w) for w in words)


def drop_empty_bio(text: str | None) -> str | None:
    """空白模板、只有身材数据的、只有名字与身高三围日期的返回 ``None``, 其余原样."""
    if text and (_NO_BIOGRAPHY.search(text) or _body_only(text) or figures_only(text)):
        return None
    return text
