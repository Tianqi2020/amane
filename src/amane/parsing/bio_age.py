"""(fork) 去掉人物简介里「现在多少岁」的写法 (``1999年1月30日出生，27岁，身高…``): 写的是当年的年龄, 过一年就错, 生日另有字段.

只删年龄, 不推算、不改写成别的数字. 过去某件事发生时的年龄 (``20歳でAVデビュー``、``年仅12岁的中学一年级生…开始``、``第一次经历是在大学一年级（18岁）``) 是事实, 不动;
分不清的 (名字后面括号里的年龄, 多是出片时的) 也不动.
"""

from __future__ import annotations

import re

_N = r"\s*[0-9０-９]{2}\s*[岁歲歳才]"
_NOW = r"(?:今年|现年|現年|现在|現在|目前)"
_COMMA = r"[，,、]"
# 年龄后面接着「时 / で / の時」等的是过去的年龄
_NOT_PAST = r"(?!\s*(?:[时時頃で]|から|の[时時頃]))"
_DATE = r"[12][0-9]{3}\s*[-/.年]\s*[0-9]{1,2}\s*[-/.月]\s*[0-9]{1,2}\s*日?"

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # 「…出生，27岁」「…生まれ、27歳」「…生まれ（27歳）」
    (re.compile(rf"(?<=出生|まれ)\s*(?:{_COMMA}\s*{_NOW}?{_N}|[（(]\s*{_NOW}?{_N}\s*[）)]){_NOT_PAST}"), ""),
    # 「1995-08-29 (31歲)」
    (re.compile(rf"(?P<date>{_DATE})\s*[（(]{_N}\s*[）)]"), r"\g<date>"),
    # 单列一项的「年齡：30歲」: 自成一行时连同这一行
    (re.compile(rf"^\s*年[龄齡齢]\s*[:：]{_N}[ \t]*(?:\n|\Z)", re.MULTILINE), ""),
    (re.compile(rf"年[龄齡齢]\s*[:：]{_N}\s*(?:{_COMMA}|[；;。])?\s*"), ""),
    # 「今年32岁的某某」
    (re.compile(rf"{_NOW}{_N}(?:的|嘅|の)(?![时時頃])"), ""),
    # 「…，现年20岁。」: 前面有逗号的连逗号一起去掉, 后面的标点留着
    (re.compile(rf"{_COMMA}\s*{_NOW}{_N}(?=\s*(?:[，,、。；;]|\Z))"), ""),
    # 「某某今年25岁，外型…」: 主语直接接后半句
    (re.compile(rf"(?<=[^\s，,、。；;！!？?]){_NOW}{_N}\s*{_COMMA}\s*(?:但是|但|却|卻)?"), ""),
    # 「她年仅21岁，但已经…」: 「年仅」多说的是过去, 只认主语是代词、后半句是「但已经」的
    (re.compile(rf"(?<=[她他])年[仅僅]{_N}\s*{_COMMA}\s*(?:但是|但|却|卻)(?=已)"), ""),
    # ``is a 30 year old JAV Idol``
    (re.compile(r"\bis (?:currently )?an? [0-9]{2}[- ]years?[- ]old (?=[aeiou])", re.IGNORECASE), "is an "),
    (re.compile(r"\bis (?:currently )?an? [0-9]{2}[- ]years?[- ]old (?=\w)", re.IGNORECASE), "is a "),
)


def strip_current_age(text: str | None) -> str | None:
    """去掉「现在多少岁」的写法; 没有这类写法时原样返回, 删完什么都不剩时为 ``None``. 幂等."""
    if not text:
        return text
    out = text
    for pattern, replacement in _RULES:
        out = pattern.sub(replacement, out)
    return text if out == text else out.strip() or None
