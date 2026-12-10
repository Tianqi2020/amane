"""同号兄弟条目的挑选规则: 与 ``Metadata`` 同号的多个条目按年份或序号区分, 见 docs/dev/data-model.md."""

import re
from collections.abc import Iterable, Sequence

from .models import Metadata

_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def year_of(value: str | None) -> int | None:
    """日期串或年份串里第一个四位年份; 没有为 None."""
    match = _YEAR_RE.search(value or "")
    return int(match.group(1)) if match else None


def years_of(meta: Metadata) -> set[int]:
    """条目的发行年份集合: 发行日、实体版发售日与配信日里出现的年份."""
    years = (year_of(value) for value in (meta.release, meta.release_physical, meta.release_digital))
    return {year for year in years if year is not None}


def match_sibling(
    siblings: Sequence[Metadata], year: int | None, *, exclude_id: int | None = None, near: bool = False
) -> Metadata | None:
    """与 ``year`` 对得上的兄弟条目: variant 就是该年份的优先, 其次发行年份相符的 (按 id 升序先到先得);
    ``near`` 为真 (用户已在审核页确认是另一部片) 且都没有时, 发行年份或年份 variant 只差一年 (跨年发售) 的条目
    恰好一个就取它, 不止一个就不猜; 刮削时自动归入只认年份完全相同.

    ``year`` 为 None 时没有可比的依据, 返回 None. ``exclude_id`` 用来排除文件当前所属的条目.
    """
    if year is None:
        return None
    pool = sorted((m for m in siblings if m.id is not None and m.id != exclude_id), key=lambda m: m.id or 0)
    for meta in pool:
        if meta.variant == str(year):
            return meta
    exact = next((meta for meta in pool if year in years_of(meta)), None)
    if exact is not None or not near:
        return exact
    close = [meta for meta in pool if any(abs(y - year) == 1 for y in _years_with_variant(meta))]
    return close[0] if len(close) == 1 else None


def _years_with_variant(meta: Metadata) -> set[int]:
    years = years_of(meta)
    if meta.variant.isdigit() and len(meta.variant) == 4:
        years.add(int(meta.variant))
    return years


def new_variant_label(existing: Iterable[str], year: int | None) -> str:
    """新兄弟条目的区分值: 年份未被占用时用年份, 否则取最小的未占用序号 (从 "2" 起)."""
    taken = set(existing)
    if year is not None and str(year) not in taken:
        return str(year)
    index = 2
    while str(index) in taken:
        index += 1
    return str(index)


def _label_year(meta: Metadata) -> int | None:
    """条目用来区分文件夹的年份: variant 是四位年份就用它, 否则取发行年份."""
    if meta.variant.isdigit() and len(meta.variant) == 4:
        return int(meta.variant)
    return year_of(meta.release)


def folder_label(meta: Metadata, siblings: Iterable[Metadata]) -> str | None:
    """同号撞名时给这部片的番号文件夹加的「(区分)」: 条目的年份 (见 ``_label_year``) 没被同号别的条目占用就用年份,
    否则用 variant 序号; 两者都没有 (主条目既无年份又无 variant) 为 None, 无从区分. variant 不写进文件名."""
    year = _label_year(meta)
    taken = {y for other in siblings if other.id != meta.id and (y := _label_year(other)) is not None}
    if year is not None and year not in taken:
        return str(year)
    return meta.variant or None
