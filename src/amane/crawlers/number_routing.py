"""片商专属站的番号路由: 只有番号前缀落在该站的前缀表里才去查它.

专属站 (giga / prestige / mgstage) 只卖自家厂牌, 对每部片都发检索只会换来一次 404 或检索落空, 还抬高被封风险.
前缀表 = 内置表 (``number_prefix_data``) ∪ 站点设置 ``extra_number_prefixes``; 设置 ``route_by_number`` 为 ``False`` 时
不限制, 保持旧行为.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from functools import lru_cache

#: 开头数字段 + 字母部分: ``200GANA-123`` / ``MIDE-824`` / ``TKTABW-125`` 的字母部分.
_LETTERS = re.compile(r"^\d*([A-Z]+)")
#: 附加项以此开头时按正则对规范化后的整个番号 (大写) 做 ``re.search``; 其余一律按字母前缀精确比较.
REGEX_MARK = "re:"


def number_prefix(number: str) -> str:
    """番号的厂牌字母前缀 (大写, 去掉开头数字段); 取不出时为空串."""
    match = _LETTERS.match(number.strip().upper())
    return match.group(1) if match else ""


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def matches(number: str, builtin: Collection[str], extra: Iterable[str] = ()) -> bool:
    """番号是否落在 ``builtin`` ∪ ``extra`` 内.

    ``extra`` 的项: ``re:`` 开头为正则 (对大写番号 ``re.search``, 非法正则忽略), 否则为字母前缀 (不分大小写,
    与番号的字母前缀整段相等, ``MI`` 不匹配 ``MIDE``).
    """
    prefix = number_prefix(number)
    if prefix and prefix in builtin:
        return True
    upper = number.strip().upper()
    for item in extra:
        text = item.strip()
        if not text:
            continue
        if text.startswith(REGEX_MARK):
            compiled = _compile(text[len(REGEX_MARK) :])
            if compiled is not None and compiled.search(upper):
                return True
        elif prefix and text.upper() == prefix:
            return True
    return False
