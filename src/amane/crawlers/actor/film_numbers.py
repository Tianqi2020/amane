"""(fork) 演员页作品表里的番号写法: 一条作品写成「错号（正号）」(sougouwiki 的勘误写法) 时两个都当候选.

整串原样折叠对不上库里的正号, 页面与库里的作品零重合, 对的演员页会被判成另一个人 (``aggregate/actor_identity.py``).
括号里不像番号的 (备注) 只去掉, 留前面的番号.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_BRACKETED = re.compile(r"^\s*(?P<head>[^（()）]+?)\s*[（(]\s*(?P<inner>[^（()）]*?)\s*[）)]\s*$")
_NUMBER_LIKE = re.compile(r"^[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*$")


def listed_numbers(text: str) -> list[str]:
    """一条作品的番号写法拆成候选番号 (前面的在前); 没有括号时原样一个."""
    match = _BRACKETED.match(text)
    if match is None:
        return [text]
    head, inner = match.group("head"), match.group("inner")
    if _NUMBER_LIKE.match(inner) and any(ch.isdigit() for ch in inner):
        return list(dict.fromkeys([head, inner]))
    return [head]


def expand_listed_numbers(numbers: Iterable[str]) -> list[str]:
    """作品表的番号逐条拆开 (``listed_numbers``), 去重保序; 空串去掉."""
    return list(dict.fromkeys(n for text in numbers if text for n in listed_numbers(text) if n))
