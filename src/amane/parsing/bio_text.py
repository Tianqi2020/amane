"""(fork) 人物简介与一句话介绍的文字清理. 纯函数.

- ``strip_page_markup``: 页面取文字时带进来的样式代码与编辑链接;
- ``intro_tagline``: 一句话介绍只有年份、罗马字名或另一个名字的, 不当介绍;
- ``not_intro_tagline``: 库里留着的这类旧值清掉;
- ``drop_conflicting_date``: 显示时去掉和本人档案矛盾的出生日期 (只去来源自己写的那一个).
"""

from __future__ import annotations

import re

__all__ = ["drop_conflicting_date", "intro_tagline", "not_intro_tagline", "strip_page_markup"]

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


def not_intro_tagline(value: str | None) -> bool:
    """栏里有内容但不是介绍 (``intro_tagline``): 只有名字或年份 (``2014``、``2017–``)."""
    return bool(value) and intro_tagline(value) is None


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
    out = re.sub(r"(?<=\S)[ 　]+([）)])", r"\1", out)
    out = re.sub(r"(^|\n)\s*[、，,。]\s*", r"\1", out)
    return out.strip()


_FULL = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_ANY_DATE = (
    rf"(?<!\d)(?P<y>(?:19|20)\d\d)\s*(?:年{_ERA_NOTE}\s*|(?P<sep>[-/.]))"
    r"(?P<m>\d{1,2})\s*(?(sep)(?P=sep)|月\s*)(?P<d>\d{1,2})(?!\d)\s*日?"
)
_BIRTH_LABEL = r"(?:(?:生年月日|誕生日|出生日期|生日)\s*(?:は|[:：为為是])?|(?:出生|生)[于於])\s*"
_BIRTH_SUFFIX = r"\s*(?:出生(?![于於在地])|生まれ|生(?![于於活まれ地年誕诞下]))"
_BIRTH_DASH = r"\s*[-–—―~〜～−]+(?=\s*[）)、，,;；。]|\s*$)"
# 开头一句里单独列出的: 括号里、逗号分号后或段首; 要带「生日」字样、「出生 / 生まれ」或表示在世的破折号
_LISTED_BIRTH = re.compile(
    rf"(?:\s*[、，,；;]\s*|(?<=[（(])|^)[她他]?(?P<label>{_BIRTH_LABEL})?{_ANY_DATE}"
    rf"(?P<suffix>{_BIRTH_SUFFIX})?(?P<dash>{_BIRTH_DASH})?(?=\s*[）)、，,；;。]|\s*$)",
    re.MULTILINE,
)
_LINE_BIRTH = re.compile(rf"[\s　]*[她他]?(?P<label>{_BIRTH_LABEL})?{_ANY_DATE}(?P<suffix>{_BIRTH_SUFFIX})?[\s　]*")
_NOT_HER_BIRTHDAY = re.compile(
    r"記載|记载|出典|実際|其实|实际|発表|公布|名義|名义|となって|としていた|当時|当时|訂正|更正"
)
"""开头一句自己在解释日期来历的 (旧名时期的资料、各处记载不一) 不动."""
_SEGMENT = re.compile(r"[^。\n]*(?:。|\n+|$)")
_PLACEHOLDER_MONTH_DAYS = frozenset({(11, 30), (1, 1)})
"""只知道年份时各站常填的月日."""
_PARTIAL_ADOPTED = re.compile(r"\d{4}(?:-00-00|-\d\d-00)?")
# 开头一句里括号内的「名字: 日期生まれ」
_NAMED_BIRTH = re.compile(rf"(?P<lead>\s*[:：]\s*){_ANY_DATE}(?:{_BIRTH_SUFFIX})(?=\s*[）)])")


# (fork, Q527) 第一句里「名字1999年9月25日出生于日本」与「名（读音、1990年11月2日）」两种没有分隔号或「生」字样的写法
_BORN_AT = re.compile(rf"{_ANY_DATE}\s*(?=出生[于於])")
_AFTER_READING = re.compile(rf"(?P<head>^[^（(。\n]*[（(][^（()）。\n]*?)\s*[、，,]\s*{_ANY_DATE}(?=\s*[）)])")
_YEAR_ONLY_NOTE = re.compile(r"\s*[（(]\s*((?:19|20)\d\d)年?\s*[-–—―~〜～−]\s*[）)]")


def drop_other_birth_year(text: str | None, adopted: str | None) -> str | None:
    """(fork, Q527) 一句话介绍里单独写出生年的「(1998-)」与采用的生日年份不同时去掉."""
    year = _date_parts(adopted)[0]
    if not text or not year:
        return text
    return _YEAR_ONLY_NOTE.sub(lambda m: m[0] if int(m[1]) == year else "", text).strip() or None


def drop_other_birthday(text: str | None, adopted: str | None) -> str | None:
    """简介里写的完整生日与采用的完整生日 ``adopted`` 矛盾时去掉那个日期 (用户 2026-12-28 同意). 采用值只到年份或年月时, 只去掉月日是
    占位写法 (11-30、01-01) 的与年份 (月份) 本身就对不上的 (Q527).

    只认说本人生日的写法: 开头一句里单独列出的, 与单独成句 / 成行的「生年月日: …」「…生まれ」. 正文叙述里的日期不动
    (旧名时期自报的生日、宠物的生日、出道日)."""
    value = (adopted or "").strip()
    ours = _FULL.fullmatch(value)
    partial = ours is None or "00" in ours.groups()[1:]
    if not text or (partial and not _PARTIAL_ADOPTED.fullmatch(value)):
        return text
    mine = None if partial else tuple(int(g) for g in ours.groups())  # type: ignore[union-attr]  # partial 为假时 ours 必已匹配

    def other(found: re.Match[str]) -> bool:
        day = (int(found["y"]), int(found["m"]), int(found["d"]))
        if mine is not None:
            return day != mine
        year, month, _ = _date_parts(value)
        return day[1:] in _PLACEHOLDER_MONTH_DAYS or bool(year and day[0] != year) or bool(month and day[1] != month)

    def listed(found: re.Match[str]) -> str:
        marked = found["label"] or found["suffix"] or found["dash"]
        return "" if marked and other(found) else found[0]

    segments = _SEGMENT.findall(text)
    for index, segment in enumerate(segments):
        body = segment.rstrip("。\n")
        alone = _LINE_BIRTH.fullmatch(body)
        if alone and (alone["label"] or alone["suffix"]) and other(alone):
            segments[index] = ""
    if segments and segments[0] and not _NOT_HER_BIRTHDAY.search(segments[0]):
        first = segments[0]
        segments[0] = _LISTED_BIRTH.sub(listed, segments[0])
        segments[0] = _BORN_AT.sub(lambda m: "" if other(m) else m[0], segments[0])
        segments[0] = _AFTER_READING.sub(lambda m: m["head"] if other(m) else m[0], segments[0])
        if segments[0] != first:  # 去掉日期后括号里剩下的空格
            segments[0] = re.sub(r"(?<=\S)[ 　]+([）)])", r"\1", segments[0])
        if partial:
            segments[0] = _NAMED_BIRTH.sub(lambda m: "" if other(m) else m[0], segments[0])
    out = "".join(segments)
    if out == text:
        return text
    out = re.sub(r"([（(])\s*[、，,；;]\s*", r"\1", out)
    out = re.sub(r"\s*[、，,；;]\s*([）)])", r"\1", out)
    out = re.sub(r"\s*[（(]\s*[）)]", "", out)
    out = re.sub(r"(^|\n)\s*[、，,；;。]\s*", r"\1", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip() or None


_CORRECTED_BIRTHDAY = (
    re.compile(r"生年月日を.{0,40}?(\d{4})年(\d{1,2})月(\d{1,2})日(?:生まれ)?に(?:訂正|修正)"),
    re.compile(
        r"(?:修正|订正|訂正|更正)(?:出生日期|生日)(?:为|為)?\s*(\d{4})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})"
    ),
)


def corrected_birthday(text: str | None) -> str | None:
    """(fork, Q531) 简介里写明「生日改正为某日」时的那个日期 (``YYYY-MM-DD``); 没写返回 ``None``."""
    for pattern in _CORRECTED_BIRTHDAY:
        if found := pattern.search(text or ""):
            year, month, day = (int(x) for x in found.groups())
            return f"{year:04d}-{month:02d}-{day:02d}"
    return None
