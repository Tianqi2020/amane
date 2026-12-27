"""(fork) 人物简介与一句话介绍的文字清理. 纯函数.

- ``strip_page_markup``: 页面取文字时带进来的样式代码与编辑链接;
- ``intro_tagline``: 一句话介绍只有年份、罗马字名或另一个名字的, 不当介绍;
- ``name_only_tagline``: 其中只是名字的那一类 (库里留着的旧值清掉);
- ``drop_conflicting_date``: 显示时去掉和本人档案矛盾的出生日期 (只去来源自己写的那一个).
"""

from __future__ import annotations

import re

__all__ = ["drop_conflicting_date", "intro_tagline", "name_only_tagline", "strip_page_markup"]

_CSS_RULE = re.compile(
    r"(?:\.mw-parser-output|@media\b|(?<![\w.])[.#][A-Za-z][\w-]*(?=[^{}。\n]{0,400}\{\s*[a-z-]+\s*:))[^{}。\n]*\{[^{}]*\}"
)
_CUT_RULE = re.compile(r"\.mw-parser-output\b[^{}。\n]*(?:\{[^{}。\n]*)?(?:…|\.\.\.)?$")  # 截断在半条规则上
_EMPTY_AT_RULE = re.compile(r"@media\b[^{}。\n]*\{\s*\}")
_EDIT_MARKS = re.compile(r"[\[［]\s*(?:编辑源代码|编辑|編輯|編集|edit)\s*[\]］]")


def strip_page_markup(text: str | None) -> str | None:
    """去掉样式规则与编辑链接; 没有时原样返回, 删完什么都不剩为 ``None``. 幂等."""
    if not text or ("{" not in text and ".mw-parser-output" not in text and not _EDIT_MARKS.search(text)):
        return text
    out = _EDIT_MARKS.sub("", text)
    while True:
        cleaned = _EMPTY_AT_RULE.sub("", _CSS_RULE.sub("", out))
        if cleaned == out:
            break
        out = cleaned
    out = _CUT_RULE.sub("", out)
    return text if out == text else out.strip() or None


_ROLE_WORDS = re.compile(
    "[優优員员者家手人女男士生星]|アイドル|モデル|タレント|グラビア|actress|actor|model|idol|singer|performer|star|writer",
    re.IGNORECASE,
)


def intro_tagline(value: str | None) -> str | None:
    """是一句介绍就原样返回: 里面得有说明身份的词 (女优、演员、model …); 只有年份或名字的返回 ``None``."""
    if value is None or _ROLE_WORDS.search(value):
        return value
    return None


def name_only_tagline(value: str | None) -> bool:
    """一句话介绍栏放的只是名字: 不是介绍 (``intro_tagline``) 且有文字; 只有年份的 (``2014``、``2017–``) 不算名字."""
    if not value or intro_tagline(value) is not None:
        return False
    return any(char.isalpha() and char not in "年月日" for char in value)


_PARTIAL = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")


def _date_parts(value: str | None) -> tuple[int, int, int]:
    match = _PARTIAL.fullmatch((value or "").strip())
    if match is None:
        return 0, 0, 0
    year, month, day = (int(p or 0) for p in match.groups())
    return year, month, day


def _compatible(first: tuple[int, int, int], second: tuple[int, int, int]) -> bool:
    """两个 (可能只到年 / 年月的) 日期不矛盾."""
    return all(not a or not b or a == b for a, b in zip(first, second, strict=True))


_HEAD_CHARS = 200
_ERA_NOTE = r"(?:\s*[〈<（(](?:昭和|平成|令和)[^〉>）)]{0,8}[〉>）)])?"
_BORN = r"(?:\s*(?:出生(?![于於在地])|生まれ|生(?![于於活まれ地])))?"
_DASH = r"(?:\s*[-–—―~〜～−]+(?=\s*[）)、，,。]|\s*$))?"


def drop_conflicting_date(text: str | None, written: str | None, adopted: str | None) -> str | None:
    """``text`` 里写的正好是来源自己的生日 ``written`` 且与采用的 ``adopted`` 矛盾时, 连同多余的标点去掉; 一样的不动.

    完整日期才认 (``1990年1月1日``、``1990-01-01``、``1990/1/1``); 一句话介绍里只写出生年的「(1998-)」另认."""
    if not text:
        return text
    theirs, ours = _date_parts(written), _date_parts(adopted)
    if not theirs[0] or not ours[0] or _compatible(theirs, ours):
        return text
    year, month, day = theirs
    out = text
    if theirs[0] != ours[0]:
        out = re.sub(rf"\s*[（(]\s*{year}年?\s*[-–—―~〜～−]\s*[）)]", "", out)
    if month and day:
        date = (
            rf"(?<!\d)(?:{year}\s*年{_ERA_NOTE}\s*0?{month}\s*月\s*0?{day}\s*日"
            rf"|{year}(?P<sep>[-/.])0?{month}(?P=sep)0?{day}(?!\d))"
        )
        lead = r"(?:(?:生年月日|誕生日|出生日期|生日)\s*[はが:：为為]?\s*|[于於]\s*)?"
        trail = rf"{_BORN}(?:\s*に(?=[^ぁ-ゖ]))?{_DASH}"
        # 只去开头一段 (第一句) 里单独列出的日期: 括号里、逗号顿号后或段首; 正文里说到生日的句子 (「公布的生日是…」) 不动.
        head = out.split("。", 1)[0][:_HEAD_CHARS]
        listed = rf"(?:\s*[、，,；;]\s*|(?<=[（(])\s*|^){lead}{date}{trail}"
        out = re.sub(listed, "", head, flags=re.MULTILINE) + out[len(head) :]
    if out == text:
        return text
    out = re.sub(r"([（(])\s*[、，,；;]\s*", r"\1", out)
    out = re.sub(r"\s*[、，,；;]\s*([）)])", r"\1", out)
    out = re.sub(r"\s*[（(]\s*[-–—―~〜～−]?\s*[）)]", "", out)
    out = re.sub(r"(^|\n)\s*[、，,。]\s*", r"\1", out)
    out = re.sub(r"(?<=\S)[ 　]+([）)])", r"\1", out)
    return out.strip()
