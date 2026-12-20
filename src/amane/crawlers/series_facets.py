"""系列清单的两个筛选维度 (纯函数): 画面形态 (2D / VR) 与来源网站 (DMM / MGSTAGE). (fork)

两者都是多选: 每个清单记住用户的选择, 没选过时显示正片部数多的一项, 并列取枚举里靠前的一项.
画面形态读取时按标题现算 (DMM 的 VR 商品标题一律带【VR】标记); 来源是作品出现在哪些网站的系列一览里, 刷新时记下.
2D 与 VR 同级, 都是正片, 不是「版本」; 一部作品可以同时出现在两个网站.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum


class WorkFormat(StrEnum):
    FLAT = "2d"
    VR = "vr"


class WorkSource(StrEnum):
    """作品出现在哪个网站的系列一览; 顺序即没选过、部数并列时的优先顺序."""

    DMM = "dmm"
    MGSTAGE = "mgstage"


_VR_MARK = re.compile(r"【VR】|\[VR\]")


def work_format(title: str | None) -> WorkFormat:
    """标题带【VR】(NFKC 后的 ``[VR]`` 同样算) 是 VR, 其余是 2D."""
    return WorkFormat.VR if _VR_MARK.search(unicodedata.normalize("NFKC", title or "")) else WorkFormat.FLAT


def work_sources(listed_on: Mapping[str, bool] | None) -> frozenset[WorkSource]:
    """作品出现过的网站 (含已下架的); 认不得的键忽略, 一个都没有时按 DMM (旧行都来自 DMM)."""
    found = frozenset(WorkSource(key) for key in listed_on or {} if key in WorkSource)
    return found or frozenset({WorkSource.DMM})


def format_counts(titles: Iterable[str | None]) -> dict[WorkFormat, int]:
    """各形态的部数, 只列出现过的形态."""
    counts: dict[WorkFormat, int] = {}
    for title in titles:
        kind = work_format(title)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def source_counts(listings: Iterable[Mapping[str, bool] | None]) -> dict[WorkSource, int]:
    """各网站的部数 (两站都有的作品两边都算), 只列出现过的网站."""
    counts: dict[WorkSource, int] = {}
    for listed_on in listings:
        for source in work_sources(listed_on):
            counts[source] = counts.get(source, 0) + 1
    return counts


def chosen[E: StrEnum](kinds: type[E], stored: Sequence[str] | None, counts: Mapping[E, int]) -> frozenset[E] | None:
    """用户为这个清单选过、且清单里仍有的项; 没选过、选的都已不在清单里时为 ``None`` (按 ``auto`` 现算). 认不得的旧值忽略."""
    if not stored:
        return None
    kept = frozenset(kinds(value) for value in stored if value in kinds and counts.get(kinds(value), 0))
    return kept or None


def auto[E: StrEnum](kinds: type[E], counts: Mapping[E, int]) -> frozenset[E]:
    """没选过时显示的项: 部数最多的一项, 并列取枚举里靠前的; 清单还没有作品时为枚举第一项."""
    top = max(counts.values(), default=0)
    return frozenset({next(kind for kind in kinds if counts.get(kind, 0) == top)})


def shown[E: StrEnum](kinds: type[E], stored: Sequence[str] | None, counts: Mapping[E, int]) -> frozenset[E]:
    return chosen(kinds, stored, counts) or auto(kinds, counts)
