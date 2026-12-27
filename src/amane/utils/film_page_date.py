"""(fork) 资料页作品表的一条是不是番号相同的另一部片 (别家用过同一个番号)."""

from __future__ import annotations

import re
from datetime import date
from difflib import SequenceMatcher

from .name_key import match_key

__all__ = ["FILM_ENTRY_SITES", "TITLE_HEAD", "entry_head", "other_film", "same_entry", "unrelated_titles"]

FILM_ENTRY_SITES = ("sougouwiki", "avwiki_perfect")
"""快照里带 ``film_entries`` (番号 -> 「日期 片名开头」) 的演员资料站."""

TITLE_HEAD = 20
"""资料页快照里每部片只存片名开头这么多个字."""

_DATE_GAP_DAYS = 200
"""同一部片各处写的发行日相差不超过这么多天 (发售、配信、再版)."""

_SHARED_RUN = 8
"""两个片名有这么长的一段相同就算对得上."""

_NEAR_GAP_DAYS = 30
_UNRELATED_MIN_CHARS = 8
"""日期差超过 30 天、两边片名都够长而完全没有关系的, 也是另一部片."""
_UNRELATED_RUN = 4
_UNRELATED_RATIO = 0.3

_TAG = re.compile(r"【[^】]*(?:】|$)")
"""片名里的【…】标记 (含没闭合的): 各站加法不同, 不参与比对."""


def _bare(title: str) -> str:
    return _TAG.sub("", title).strip()


def entry_head(title: str) -> str:
    """资料页快照里存的片名开头: 先去掉【…】再截断."""
    return _bare(title)[:TITLE_HEAD]


def same_entry(entry: str | None, release: str, title: str | None) -> bool:
    """``entry`` (「日期 片名开头」) 能确认就是本片: 发行日相差 30 天以内且片名对得上. 任一边缺日期或片名时不算."""
    day, _, head = (entry or "").partition(" ")
    try:
        gap = abs((date.fromisoformat(day) - date.fromisoformat(release[:10])).days)
    except ValueError:
        return False
    key, ours = match_key(_bare(head)), match_key(_bare(title or ""))
    if gap > _NEAR_GAP_DAYS or not key or not ours:
        return False
    if key in ours or ours in key:
        return True
    matcher = SequenceMatcher(None, key, ours, autojunk=False)
    return matcher.find_longest_match().size >= _SHARED_RUN or matcher.ratio() >= 0.6


def unrelated_titles(a: str, b: str) -> bool:
    """(fork) 两个折叠过的片名完全没有关系: 最长公共段不到 4 个字且相似度低于 0.3."""
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return matcher.find_longest_match().size < _UNRELATED_RUN and matcher.ratio() < _UNRELATED_RATIO


def other_film(entry: str | None, release: str, title: str | None) -> bool:
    """``entry`` (``film_entries`` 的值: 「日期 片名开头」) 与本片发行日差 200 天以上、片名也对不上; 或差 30 天以上、两边片名都不短而完全没有关系.
    任一边缺日期或片名时不算."""
    day, _, head = (entry or "").partition(" ")
    try:
        gap = abs((date.fromisoformat(day) - date.fromisoformat(release[:10])).days)
    except ValueError:
        return False
    key, ours = match_key(_bare(head)), match_key(_bare(title or ""))
    if gap <= _NEAR_GAP_DAYS or not key or not ours or key in ours or ours in key:
        return False
    if min(len(key), len(ours)) >= _UNRELATED_MIN_CHARS and unrelated_titles(key, ours):
        return True
    if gap <= _DATE_GAP_DAYS:
        return False
    matcher = SequenceMatcher(None, key, ours, autojunk=False)
    shared = matcher.find_longest_match().size
    return shared < _SHARED_RUN and SequenceMatcher(None, key, ours[: len(key)], autojunk=False).ratio() < 0.6
