"""片商专属站的番号路由: 只有番号前缀落在该站的前缀表里才去查它.

专属站 (giga / prestige / mgstage) 只卖自家厂牌, 对每部片都发检索只会换来一次 404 或检索落空, 还抬高被封风险.
前缀表 = 内置表 (``number_prefix_data``) ∪ 站点设置 ``extra_number_prefixes``; 设置 ``route_by_number`` 为 ``False`` 时
不限制, 保持旧行为.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from functools import lru_cache

import structlog

from .number_prefix_data import MGSTAGE_PREFIXES

logger = structlog.get_logger(__name__)

#: 开头数字段 + 字母部分: ``200GANA-123`` / ``MIDE-824`` / ``TKTABW-125`` 的字母部分.
_LETTERS = re.compile(r"^\d*([A-Z]+)")
#: 分隔符前的整段厂牌 (含数字): ``T28-123`` 的 ``T28``, ``1ALDN-001`` 的 ``1ALDN``, ``200GANA-123`` 的 ``200GANA``.
_FULL = re.compile(r"^([A-Z0-9]+)[-_ ]")
#: 附加项以此开头时按正则对规范化后的整个番号 (大写) 做 ``re.search``; 其余一律按字母前缀精确比较.
REGEX_MARK = "re:"


def number_prefix(number: str) -> str:
    """番号的厂牌字母前缀 (大写, 去掉开头数字段); 取不出时为空串."""
    match = _LETTERS.match(number.strip().upper())
    return match.group(1) if match else ""


def is_mgs_number(number: str) -> bool:
    """番号的厂牌前缀归 MGS (``MGSTAGE_PREFIXES``, 内置表): 它的片可能有 MGS 配信版. 带数字段的站内番号 (``107STKO-005``) 取字母部分."""
    return number_prefix(number) in MGSTAGE_PREFIXES


def number_prefixes(number: str) -> tuple[str, ...]:
    """番号可能的厂牌前缀候选, 去重保序: 先「完整前缀」(分隔符前的整段, 含数字), 再「字母部分」.

    ``T28-123`` -> (``T28``, ``T``); ``1ALDN-001`` -> (``1ALDN``, ``ALDN``); ``MIDE-824`` -> (``MIDE``,);
    没有分隔符 (``MIDE824``) 时只有字母部分. 完整前缀不含字母 (纯数字) 时不收.
    """
    upper = number.strip().upper()
    out: list[str] = []
    full = _FULL.match(upper)
    if full and any(ch.isalpha() for ch in full.group(1)):
        out.append(full.group(1))
    letters = number_prefix(upper)
    if letters and letters not in out:
        out.append(letters)
    return tuple(out)


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error as exc:
        logger.warning("invalid number prefix regex, ignored", pattern=pattern, error=str(exc))  # (fork)
        return None


def matches(number: str, builtin: Collection[str], extra: Iterable[str] = ()) -> bool:
    """番号是否落在 ``builtin`` ∪ ``extra`` 内.

    ``extra`` 的项: ``re:`` 开头为正则 (对大写番号 ``re.search``, 非法正则忽略), 否则为字母前缀 (不分大小写,
    与番号的完整前缀 (``T28``) 或字母前缀整段相等, ``MI`` 不匹配 ``MIDE``).
    """
    candidates = number_prefixes(number)
    if any(prefix in builtin for prefix in candidates):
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
        elif text.upper() in candidates:
            return True
    return False
