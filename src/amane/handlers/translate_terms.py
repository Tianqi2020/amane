"""翻译前的术语表 (原样保留的名字): 从演员 / 片商 / 系列等收集, 经 ``llm/term_guard.py`` 做占位符保护与译后校验."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from ..utils.language import has_han

__all__ = ["actor_terms", "known_names_in", "split_parenthetical", "usable_term"]

_MIN_GLOBAL_LEN = 3


def usable_term(name: str, *, own: bool = False) -> bool:
    """库里的名字能不能当术语: 本人名字与别名只要不是单字; 其他名字至少 3 字, 或恰为 2 个汉字.

    过短的假名名字 (如「ひな」) 会误伤普通词句里的同形片段, 故不作全库匹配.
    """
    name = name.strip()
    if len(name) < 2:
        return False
    if own or len(name) >= _MIN_GLOBAL_LEN:
        return True
    return all(has_han(ch) for ch in name)


def known_names_in(text: str, names: Iterable[str]) -> list[str]:
    """``names`` 中出现在 ``text`` 里、且够长可全库匹配的名字."""
    return [n for n in names if n and n in text and usable_term(n)]


def actor_terms(
    name: str,
    own_aliases: Iterable[str],
    text: str,
    known: tuple[Sequence[str], Sequence[str], Sequence[str]],
) -> tuple[list[str], list[str]]:
    """演员简介的术语表 ``(必需, 可省略)``; ``known`` = ``Repository.list_protected_names()`` 的三组名字.

    必需 = 本人展示名, 加简介里出现的库内其他演员名与带假名 / 字母的片商、系列名;
    可省略 = 本人别名、其他演员别名、纯汉字的片商 / 系列名 (「無垢」这类可能只是普通词): 译文可以省略, 保留则必须原样.
    """
    people, orgs, known_aliases = known
    required = [name.strip()] if usable_term(name, own=True) and name.strip() in text else []
    required += known_names_in(text, people)
    org_hits = known_names_in(text, orgs)
    required += [n for n in org_hits if not all(has_han(ch) for ch in n)]
    optional = [n for n in org_hits if all(has_han(ch) for ch in n)]
    optional += [n.strip() for n in own_aliases if usable_term(n, own=True) and n.strip() in text]
    optional += known_names_in(text, known_aliases)
    required = [*dict.fromkeys(required)]
    return required, [*dict.fromkeys(n for n in optional if n not in required)]


_PAREN = re.compile(r"^(?P<base>[^()（）]+?)\s*[(（](?P<inner>[^()（）]+)[)）]$")


def split_parenthetical(name: str) -> tuple[str, str | None]:
    """``本名（别名）`` 拆成 ``(本名, 别名)``; 没有括号时别名为 ``None``."""
    match = _PAREN.match(name.strip())
    if match is None:
        return name.strip(), None
    return match["base"].strip(), match["inner"].strip()
