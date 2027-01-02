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
    r"|(?<![A-Za-z])[A-K]\s*(?:カップ|-?cup(?![a-z]))"
    # (fork, Q527) 只有年月的日期、「厘米」「n/a」、「罩杯：E」、身材串里单独的「/56」
    r"|(?:19|20)\d\d\s*年\s*\d{1,2}\s*月|\d{2,3}\s*厘米|(?<![A-Za-z])n\s*/\s*a(?![A-Za-z])"
    r"|罩杯\s*[:]?\s*[A-K](?![A-Za-z])(?:\s*(?:cup|カップ))?|(?<=\))\s*/\s*\d{2,3}(?![\d/年.-])",
    re.IGNORECASE,
)
_FIGURE_LABEL = re.compile(
    r"(?:(?:身長|身高)\s*[と・]?\s*(?:サイズ)?|体重|スリーサイズ|サイズ|三围|三圍|生年月日|誕生日|出生日期|生日|height|birthday|measurements|罩杯|出生[于於])\s*[:]?"
    r"|(?<![^\s,。.;:/])(?:出道日期|出道|引退|デビュー(?!作)|AVデビュー)\s*[:]?(?=\s*(?:[,。.;/]|\n|$|(?:19|20)\d\d))",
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


_EVENT = re.compile(r"(?<![^\s,。.;:/])(?:出道|引退|デビュー)(?=\s*(?:[,。.;/]|\n|$))")


_RENAME_PART = r"[「『]?[^「」『』()（）\[\]→]{1,24}[」』]?\s*[(（\[][^()（）\[\]]{1,40}[)）\]]"
_RENAME_CHAIN = re.compile(rf"{_RENAME_PART}(?:\s*→\s*{_RENAME_PART})+")


def rename_chain_only(text: str) -> bool:
    """(fork, Q330) 整篇只是改名与所属事务所的箭头记录 (「甲(事务所)→乙(フリー)」): 全是专名, 没有可翻译的话."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and all(_RENAME_CHAIN.fullmatch(line) for line in lines)


def figures_only(text: str) -> bool:
    """除去身高三围与日期后至多剩一个名字 (「月見伊織. 156cm / 35 - 25 - 35. 1995-08-29」)."""
    rest, found = _FIGURES.subn("/", unicodedata.normalize("NFKC", text))
    # (fork, Q527) 「2016.10.31 引退」: 日期加一个没说别的话的栏目也算两项
    found += len(_EVENT.findall(rest)) if found else 0
    if found < 2:  # 只有一栏 (「Height: 160cm」) 照原有口径保留
        return False
    rest = re.sub(r"\([A-Za-z' .]+\)", "/", rest)  # (fork, Q527) 名字后括号里的罗马字读法还是同一个名字
    words = [w for w in (piece.strip() for piece in _BETWEEN.split(_FIGURE_LABEL.sub("/", rest))) if w]
    return len(words) <= 1 and all(_NAME_LIKE.fullmatch(w) and not _NOT_A_NAME.search(w) for w in words)


def drop_empty_bio(text: str | None) -> str | None:
    """空白模板、只有身材数据的、只有名字与身高三围日期的返回 ``None``, 其余原样."""
    if text and (_NO_BIOGRAPHY.search(text) or _body_only(text) or figures_only(text)):
        return None
    return text
