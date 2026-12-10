"""翻译时「原样保留」的专名保护 (人名、别名、片商、系列等).

为什么用占位符而不是只靠提示词: 模型会把假名人名擅自改成编造的汉字 (水谷あおい→水谷蔚), 或把日文汉字写法转成简体
(斎藤→斋藤); 提示词只能降低概率. 做法是翻译前把术语表里出现在原文中的名字替换成 ``⟦T1⟧`` 这类模型没有理由翻译的占位符,
译后还原, 还原时核对: 占位符一个不能少、不能多出陌生编号. 还原后的名字是从原文逐字复制的, 不会再经过简繁转换.
提示词里同时说明占位符要原样保留 (见 ``PLACEHOLDER_NOTE``).

纯函数, 不依赖数据库; 术语表由调用方收集 (``handlers/translate_terms.py``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

__all__ = ["PLACEHOLDER_NOTE", "GuardedText", "has_placeholders", "missing_terms", "protect"]

_OPEN = "⟦"
_CLOSE = "⟧"
_MARK = re.compile(rf"{_OPEN}\s*T(\d+)\s*{_CLOSE}")

PLACEHOLDER_NOTE = (
    f"文中形如 {_OPEN}T1{_CLOSE} 的标记是人名、公司名等专有名词的占位符, 必须在译文中原样保留 "
    f"(包括 {_OPEN}{_CLOSE} 与编号), 不要翻译、改写、删除、合并或重复, 位置按译文语序自然放置. "
    "文中直接写出的人名也保持原写法, 不要把假名人名转写成汉字, 不要把日文汉字改成简体."
)
"""追加到系统提示词的占位符说明."""


def has_placeholders(text: str) -> bool:
    """文本里是否带占位符 (翻译器据此给系统提示词追加占位符说明)."""
    return _MARK.search(text) is not None


@dataclass(frozen=True)
class GuardedText:
    """``protect`` 的结果: ``text`` 是替换占位符后送翻译的文本, ``terms[i]`` 对应占位符 ``T{i+1}``."""

    text: str
    terms: tuple[str, ...] = ()
    optional: frozenset[int] = frozenset()
    """``terms`` 里允许译文省略的下标 (别名: 模型常把括号里的读音别名并掉, 不算改名)."""

    def restore(self, translated: str) -> str | None:
        """把译文里的占位符还原成原名. 必需名字的占位符丢失、或出现陌生编号时返回 ``None`` (视为译文不合格)."""
        if not self.terms:
            return translated
        seen: set[int] = set()
        bad = False

        def repl(match: re.Match[str]) -> str:
            nonlocal bad
            index = int(match.group(1))
            if not 1 <= index <= len(self.terms):
                bad = True
                return match.group(0)
            seen.add(index)
            return self.terms[index - 1]

        restored = _MARK.sub(repl, translated)
        required = {i + 1 for i in range(len(self.terms)) if i not in self.optional}
        if bad or not required <= seen:
            return None
        return restored


def protect(text: str, terms: Iterable[str], optional: Iterable[str] = ()) -> GuardedText:
    """把 ``terms`` (必需保留) 与 ``optional`` (别名, 可被译文省略) 里出现在 ``text`` 的名字换成占位符
    (同名同号, 长名优先, 不重叠); 一个都没出现则原样返回."""
    required_set = {t.strip() for t in terms if t and t.strip()}
    optional_set = {t.strip() for t in optional if t and t.strip()} - required_set
    present = sorted({t for t in required_set | optional_set if t in text}, key=lambda t: (-len(t), t))
    if not present:
        return GuardedText(text)
    pattern = re.compile("|".join(re.escape(t) for t in present))
    order: dict[str, int] = {}

    def repl(match: re.Match[str]) -> str:
        name = match.group(0)
        index = order.setdefault(name, len(order) + 1)
        return f"{_OPEN}T{index}{_CLOSE}"

    guarded = pattern.sub(repl, text)
    names = tuple(sorted(order, key=order.__getitem__))
    return GuardedText(guarded, names, frozenset(i for i, n in enumerate(names) if n not in required_set))


def missing_terms(source: str, translated: str, terms: Iterable[str]) -> list[str]:
    """术语表里在原文出现、却没有原样出现在译文里的名字 (译后校验, 与占位符还原互为双保险)."""
    return sorted({t for t in terms if t and t in source and t not in translated})
