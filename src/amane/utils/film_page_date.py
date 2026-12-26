"""(fork) 资料页作品表的一条是不是番号相同的另一部片 (别家用过同一个番号)."""

from __future__ import annotations

from datetime import date
from difflib import SequenceMatcher

from .name_key import match_key

__all__ = ["TITLE_HEAD", "other_film"]

TITLE_HEAD = 20
"""资料页快照里每部片只存片名开头这么多个字."""

_DATE_GAP_DAYS = 200
"""同一部片各处写的发行日相差不超过这么多天 (发售、配信、再版)."""

_SHARED_RUN = 8
"""两个片名有这么长的一段相同就算对得上."""


def other_film(entry: str | None, release: str, title: str | None) -> bool:
    """``entry`` (``film_entries`` 的值: 「日期 片名开头」) 与本片发行日差 200 天以上、片名也对不上. 任一边缺日期或片名时不算."""
    day, _, head = (entry or "").partition(" ")
    try:
        gap = abs((date.fromisoformat(day) - date.fromisoformat(release[:10])).days)
    except ValueError:
        return False
    key, ours = match_key(head), match_key(title or "")
    if gap <= _DATE_GAP_DAYS or not key or not ours or key in ours or ours in key:
        return False
    matcher = SequenceMatcher(None, key, ours, autojunk=False)
    shared = matcher.find_longest_match().size
    return shared < _SHARED_RUN and SequenceMatcher(None, key, ours[: len(key)], autojunk=False).ratio() < 0.6
