"""系列清单作品的画面形态 (纯函数): 2D 与 VR 同级, 都是正片, 不是「版本」. (fork)

同一个 DMM 系列常混着 2D 与 VR 作品; 系列页按形态多选显示, 每个清单记住用户的选择, 没选过时显示部数多的一种.
形态读取时按标题现算, 不落库: DMM 的 VR 商品标题一律带【VR】标记 (配信与通販同一写法).
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum


class WorkFormat(StrEnum):
    FLAT = "2d"
    VR = "vr"


_VR_MARK = re.compile(r"【VR】|\[VR\]")


def work_format(title: str | None) -> WorkFormat:
    """标题带【VR】(NFKC 后的 ``[VR]`` 同样算) 是 VR, 其余是 2D."""
    return WorkFormat.VR if _VR_MARK.search(unicodedata.normalize("NFKC", title or "")) else WorkFormat.FLAT


def format_counts(titles: Iterable[str | None]) -> dict[WorkFormat, int]:
    """各形态的部数, 只列出现过的形态."""
    counts: dict[WorkFormat, int] = {}
    for title in titles:
        kind = work_format(title)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def chosen_formats(stored: Sequence[str] | None, counts: Mapping[WorkFormat, int]) -> frozenset[WorkFormat] | None:
    """用户为这个清单选过、且清单里仍有的形态; 没选过、选的都已不在清单里时为 ``None`` (按 ``auto_formats`` 现算)."""
    if not stored:
        return None
    kept = frozenset(WorkFormat(value) for value in stored if value in WorkFormat and counts.get(WorkFormat(value), 0))
    return kept or None


def auto_formats(counts: Mapping[WorkFormat, int]) -> frozenset[WorkFormat]:
    """没选过时显示的形态: 部数最多的一种, 并列取 2D; 清单还没有作品时为 2D."""
    if not counts:
        return frozenset({WorkFormat.FLAT})
    top = max(counts.values())
    return frozenset({next(kind for kind in WorkFormat if counts.get(kind, 0) == top)})


def shown_formats(stored: Sequence[str] | None, counts: Mapping[WorkFormat, int]) -> frozenset[WorkFormat]:
    return chosen_formats(stored, counts) or auto_formats(counts)
