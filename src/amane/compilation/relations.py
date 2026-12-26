"""avbase 收录名单的归类. ``children`` 混着三种东西, 要按品番分组才看得出是哪一种:

- 同一品番有两条以上: 真的收录了几部作品, 这一组就是名单. 几组都有两条以上时, 是同一批内容在几家的编号, 取最长的一组;
  晚于本片发售的那几条是后来从它剪出来或换番号再卖的, 不算收录 (只晚几天的见 ``judge._Library.listed``).
- 编号就是本片番号加尾号或字母: 同一张 DVD 的配信拆段, 不是合集.
- 每个品番只有一条: 同一部片换番号再卖, 是别名; 对照片库时别名与本片番号等价.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .avbase import WorkRef
from .numbers import letter_part_base, number_key, same_product_part, split_label

__all__ = ["ChildrenKind", "ChildrenVerdict", "classify_children"]


class ChildrenKind(StrEnum):
    NONE = "none"
    MERGED = "merged"
    PARTS = "parts"
    ALIAS = "alias"


@dataclass(frozen=True, slots=True)
class ChildrenVerdict:
    kind: ChildrenKind
    groups: tuple[tuple[WorkRef, ...], ...] = ()
    """收录名单 (``MERGED``), 条数最多的在前. 站点把后来从本片剪出的短片也写成 children, 哪一组真的被收录要看发售日
    (``judge._Library.listed``), 其中换番号再卖的认作别名 (``judge._Library._resold``)."""
    aliases: tuple[WorkRef, ...] = ()
    """本片的其它番号: ``ALIAS`` 的全部, 与 ``MERGED`` 里只有一条的品番."""


def classify_children(number: str, children: Sequence[WorkRef]) -> ChildrenVerdict:
    own = number_key(number)
    others = [ref for ref in children if ref.key and ref.key != own and not same_product_part(number, ref.number)]
    if not others:
        return ChildrenVerdict(ChildrenKind.PARTS if children else ChildrenKind.NONE)
    groups: dict[str, list[WorkRef]] = {}
    for ref in others:
        groups.setdefault(split_label(ref.number), []).append(ref)
    merged = {label: refs for label, refs in groups.items() if len(refs) > 1 and not _letter_parts(refs)}
    if merged:
        # 条数相同时按品番名排, 结果不随站点给出的次序变
        ordered = sorted(merged, key=lambda name: (-len(merged[name]), name))
        singles = [refs[0] for refs in groups.values() if len(refs) == 1]
        return ChildrenVerdict(
            ChildrenKind.MERGED, tuple(_by_number(merged[label]) for label in ordered), tuple(singles)
        )
    if any(len(refs) > 1 for refs in groups.values()):
        return ChildrenVerdict(ChildrenKind.PARTS)
    return ChildrenVerdict(ChildrenKind.ALIAS, aliases=tuple(refs[0] for refs in groups.values()))


def _letter_parts(refs: Sequence[WorkRef]) -> bool:
    """几条只差末尾字母 (``J-9900813A`` / ``B`` / ``C``): 同一件商品的分段."""
    bases = {letter_part_base(ref.number) for ref in refs}
    return len(bases) == 1 and None not in bases


def _by_number(refs: Sequence[WorkRef]) -> tuple[WorkRef, ...]:
    """站点给的次序不可靠 (同一部的几条常是倒序), 按编号排; 数字段按大小比, 99 在 100 之前."""
    return tuple(sorted(refs, key=lambda ref: [part.zfill(8) for part in re.split(r"(\d+)", ref.key)]))
