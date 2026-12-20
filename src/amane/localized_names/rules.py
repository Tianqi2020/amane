"""中文版的取值规则 (纯函数): 字形转换、去掉假名读音、多来源一致的判定.

取值顺序 手动 > 公认 > 字形 > 机翻 由生成任务 (``handlers/name_localize.py``) 按这里的结果排; 这里不读库、不联网.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from ..enums import Language
from ..utils import zhconv
from ..utils.glyphs import to_target_glyphs
from ..utils.language import has_han, has_kana

__all__ = [
    "Agreement",
    "agree",
    "expand_iteration_mark",
    "fold",
    "rule_value",
    "source_key",
    "strip_reading",
    "to_variant",
    "usable_candidate",
]

_READING = re.compile(r"^(?P<base>.+?)\s*[（(](?P<inner>[^()（）]+)[)）]$")
_KANA_READING = re.compile(r"^[\u3041-\u309f\u30a0-\u30ff\uff66-\uff9f\s・ー]+$")
_SPACES = re.compile(r"[\s\u3000]+")
_ZH_LOCALE = {Language.ZH_CN: "zh-cn", Language.ZH_TW: "zh-tw"}


def source_key(text: str) -> str:
    """原名的定位键: 去掉首尾空白后的 SHA-256 前 32 位 (片名长, 各种类统一按摘要定位)."""
    return hashlib.sha256(text.strip().encode()).hexdigest()[:32]


def strip_reading(text: str) -> str:
    """「英文或汉字 (假名读音)」去掉括号里的读音; 括号里不全是假名、或括号前本身含假名时原样返回."""
    match = _READING.match(text.strip())
    if match is None or not _KANA_READING.match(match["inner"]) or has_kana(match["base"]):
        return text.strip()
    return match["base"].strip()


def expand_iteration_mark(text: str) -> str:
    """「々」换成前一个汉字 (中文不用这个符号: 佐々木 -> 佐佐木); 前面不是汉字的不动."""
    out: list[str] = []
    for ch in text:
        out.append(out[-1] if ch == "々" and out and has_han(out[-1]) else ch)
    return "".join(out)


def rule_value(text: str, target: Language) -> str | None:
    """不含假名的名字按字形转成目标中文 (英文、数字原样), 去掉括号里的假名读音; 含假名的要公认或机翻, 返回 ``None``."""
    base = strip_reading(text)
    if not base or has_kana(base):
        return None
    if not has_han(base):
        return base
    return to_target_glyphs(expand_iteration_mark(base), target)


def fold(text: str, target: Language) -> str:
    """比较用的折叠: 去空白、展开「々」、转成目标字形、小写. 两个来源的写法折叠后相同才算一致."""
    return to_target_glyphs(expand_iteration_mark(_SPACES.sub("", text)), target).lower()


def to_variant(text: str, target: Language) -> str:
    """中文转成目标简繁 (目标不是中文时原样)."""
    locale = _ZH_LOCALE.get(target)
    return zhconv.convert(text, locale) if locale is not None else text


@dataclass(frozen=True, slots=True)
class Agreement:
    value: str
    """采用的写法 (第一个支持它的来源的原写法, 转成目标简繁)."""
    sources: dict[str, list[str]] = field(default_factory=dict)
    """各来源给的写法 (原样), 写进依据."""


def usable_candidate(value: str) -> bool:
    """能当中文名的来源写法: 有汉字、不含假名."""
    text = value.strip()
    return bool(text) and has_han(text) and not has_kana(text)


def agree(
    candidates: Mapping[str, Iterable[str]],
    target: Language,
    *,
    min_sources: int,
) -> Agreement | None:
    """各独立来源 (键) 给的中文名里, 折叠后同一个写法有不少于 ``min_sources`` 个来源支持才采用.

    一个来源自己给了几个不同写法的, 这个来源不算 (说不清是哪一个); 达标的写法不止一个也不采用.
    """
    raw: dict[str, list[str]] = {}
    support: dict[str, list[str]] = {}
    for source, values in candidates.items():
        usable = [v.strip() for v in values if usable_candidate(v)]
        if not usable:
            continue
        raw[source] = usable
        folded = {fold(v, target) for v in usable}
        if len(folded) != 1:
            continue
        support.setdefault(folded.pop(), []).append(source)
    winners = [key for key, sources in support.items() if len(sources) >= min_sources]
    if len(winners) != 1:
        return None
    first = support[winners[0]][0]
    return Agreement(value=to_variant(expand_iteration_mark(raw[first][0]), target), sources=raw)
