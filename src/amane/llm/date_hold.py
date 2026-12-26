"""(fork) 原文里的年月日先换成占位符送翻译, 译完原样换回 (不合格时的最后一种问法).

本机模型会给「8月1日 - 」补一个编出来的出生年, 把笔误「8月3月」「11月8日」改成它猜的日子; 同样的请求换提示词、调温度、分段都照样编
(译后检查 ``year_invented`` / ``date_invented``). 模型看不到数字就编不出来. 日文的年月日 (含年号) 写法在中文里照样成立, 换回原文即可.
占位符沿用 ``term_guard`` 的 ``⟦T1⟧`` 写法, 编号接在原文已有的后面. 纯函数.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

__all__ = ["hold_dates", "release_dates"]

_ERA_YEAR = r"(?:昭和|平成|令和|大正)\s*(?:\d{1,2}|元)"
_YEAR = rf"(?:{_ERA_YEAR}|(?<!\d)(?:19|20)\d\d)\s*年(?!代)"
_ERA_NOTE = rf"(?:\s*[〈（(【\[]\s*{_ERA_YEAR}\s*年?\s*[〉）)】\]])?"  # 1998年〈平成10年〉
_MONTH_DAY = r"(?<!\d)\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号月])"  # 含笔误「8月3月」
_MONTH = r"(?<!\d)\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号月])?"
_DATE = re.compile(
    rf"(?:{_YEAR}{_ERA_NOTE}(?:\s*{_MONTH})?|{_MONTH_DAY})(?:\s*週)?"
)  # 「6月19日週」: 不然模型读成「第几周」
_NUMBERED = re.compile(r"⟦\s*T(\d+)\s*⟧")


def hold_dates(text: str) -> tuple[str, dict[int, str]]:
    """``(换过占位符的文本, {编号: 原文写法})``; 没有日期时编号表为空."""
    number = max((int(n) for n in _NUMBERED.findall(text)), default=0)
    held: dict[int, str] = {}

    def hold(match: re.Match[str]) -> str:
        nonlocal number
        number += 1
        held[number] = match[0]
        return f"⟦T{number}⟧"

    return _DATE.sub(hold, text), held


def release_dates(answer: str, piece: str, held: Mapping[int, str]) -> str | None:
    """把 ``piece`` (送出的这一段) 里的日期占位符在译文里换回原文; 有哪个不是恰好出现一次时返回 ``None``."""
    for number, original in held.items():
        if f"⟦T{number}⟧" not in piece:
            continue
        value = original.replace("週", "周")
        # 模型常在占位符后再接一个「年」(「⟦T1⟧年」「⟦T1⟧年度」), 换回后成了「5月1日年」; 「⟦T1⟧日」成了「8月1日日」
        extra = r"(?:\s*年(?![底初末中内间代龄纪限前后]))?" if value.endswith(("年", "月", "日", "号", "周")) else ""
        if value.endswith(("日", "号")):
            extra += r"(?:\s*[日号](?![本期常子后前语元系]))?"
        written = re.compile(rf"[⟦\[［【]\s*[TＴ]\s*{number}\s*[⟧\]］】]{extra}")
        answer, count = written.subn(lambda _, value=value: value, answer)
        if count != 1:
            return None
    return answer
