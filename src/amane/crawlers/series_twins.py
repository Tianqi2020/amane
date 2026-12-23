"""(fork) 同一片商的同名系列: DMM 有时给一个系列开两个系列 ID, 作品分在两处, 只读一个会少一部分.

配对只看名字与片商: 名字写法相同或只是被打了码 (``named_same``), 且对方收有本系列主要片商的作品. 不限片商会并错, 不同片商常有同名系列;
对方是别家的系列时也只取这家片商的作品. 数据只来自 r18 镜像, 不另请求 DMM.
"""

from collections.abc import Sequence
from typing import Final

from ..aggregate.unmask import MASK_CHARS, wildcard_equal
from ..utils.name_key import match_key
from .r18dev import R18Repository
from .r18dev.models import R18SeriesWork

__all__ = ["named_same", "twin_works"]

_PLACEHOLDERS: Final = frozenset("○〇◯")
"""泛指占位: 能换成很多个具体名字, 只看名字认不出是不是同一个系列."""


def named_same(listed: str, series: str) -> bool:
    """DMM 的系列名 ``listed`` 与 ``series`` 写法相同, 或只是被打了码 (露出的字不少于一半, 不含泛指占位)."""
    left, right = match_key(listed), match_key(series)
    if not left or left == right:
        return bool(left)
    masked = sum(ch in MASK_CHARS for ch in left)
    return not _PLACEHOLDERS & set(left) and 2 * masked <= len(left) and wildcard_equal(left, right)


async def twin_works(repo: R18Repository, series_id: int) -> Sequence[R18SeriesWork]:
    """与 ``series_id`` 同名的其它系列 ID 下、同一家片商的作品; 没有主要片商 (合集、联动) 的系列不找."""
    maker = await repo.main_maker(series_id)
    if maker is None:
        return []
    names = {s.id: s.name_ja for s in await repo.list_series_with_maker(maker) if s.id is not None and s.name_ja}
    own = names.pop(series_id, None)
    if own is None:
        return []
    twins = [other for other, name in names.items() if named_same(name, own) or named_same(own, name)]
    return [work for twin in twins for work in await repo.list_series_works(twin, maker_id=maker)]
