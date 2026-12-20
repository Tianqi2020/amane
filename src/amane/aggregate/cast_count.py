"""(fork) 片名里写的出演人数 (「4名収録」「美人上司2人」) 与名单人数的核对 (用户 12-20): 纯函数, 不读库.

两条规则 (``engine._supplement_costars`` 用):

1. **单一来源补入要人数对得上**: 只有一个站点组列了、演员库里确认真实存在的共演, 本来可以直接补进名单; 片名写了人数时, 补入后的名单人数必须等于片名的人数
   (``count_matches``), 对不上进待审 (``CostarReason.COUNT_MISMATCH``). 片名没写人数时不拦.
2. **官方名单人数与片名一致就按官方名单** (``official_list_is_complete``): 官方来源列了名单、它的非男人数正好等于片名的人数时, 官方名单就是完整的,
   别的来源多列的人 (官方没列) 不留 —— 官方没列某人只有在人数对不上时才需要看别的证据.

片名里的人数只认「N人 / N名」写法 (全角数字与一位汉字数字也认), 排除不是人数的用法 (「10年に1人」「2人きり」「3人目」「人間」); 同一部片的几个片名写了不同的人数
(或同一片名里有几个不同的数字) 时取不出, 当没写. 1 人不算 (单人片名名单只有一人, 没有可核对的共演).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from ..crawlers.models import FilmActor
from ..enums import ActorGender

__all__ = ["count_matches", "official_list_is_complete", "stated_cast_size"]

_KANJI = {"二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_COUNT = re.compile(
    r"(?<![0-9０-９に])(?P<n>[0-9０-９]{1,2}|[二三四五六七八九十])\s*(?P<unit>人|名)(?![間目前中気分生達きだっ数ず])"
)
_MAX_STATED = 20
"""写得出的上限: 再多的 (「100人斬り」「50人」) 是噱头, 不是名单人数."""


def _value(token: str) -> int:
    if token in _KANJI:
        return _KANJI[token]
    return int(token.translate(str.maketrans("０１２３４５６７８９", "0123456789")))


def stated_cast_size(titles: Iterable[str]) -> int | None:
    """各片名里写的出演人数; 没写、写了不同的数字、或超出 2..``_MAX_STATED`` 时为 ``None``."""
    found: set[int] = set()
    for title in titles:
        for match in _COUNT.finditer(title or ""):
            found.add(_value(match.group("n")))
    found = {n for n in found if 2 <= n <= _MAX_STATED}
    return next(iter(found)) if len(found) == 1 else None


def count_matches(stated: int | None, *, non_male: int, total: int | None = None) -> bool:
    """名单 (补入后) 的非男人数 ``non_male`` (或含男优的总人数 ``total``) 等于片名人数; 片名没写人数 (``None``) 不拦."""
    if stated is None:
        return True
    return non_male == stated or (total is not None and total == stated)


def official_list_is_complete(stated: int | None, official: Sequence[FilmActor]) -> bool:
    """片名写了人数、且某份官方名单的非男人数等于它: 官方名单就是完整的名单."""
    if stated is None:
        return False
    return sum(1 for item in official if item.name and item.gender != ActorGender.MALE) == stated
