"""(fork) DMM 把同一个系列登记了两次、名字又不同的: 两个本地系列的作品清单大半相同, 提给人定要不要合并 (纯函数).

只提不自动合并: 联动企划、同一批作品另组的合集系列也会这样重合, 单看清单分不出来. 名字相同的不在这里, 清单已由 ``crawlers/series_twins.py`` 合起来.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import combinations
from typing import Final

__all__ = ["SeriesOverlap", "overlapping_series"]

MIN_SHARED: Final = 5
MIN_SHARE: Final = 0.5
"""相同的作品要占较短那张清单的一半以上."""


@dataclass(frozen=True)
class SeriesOverlap:
    names: tuple[str, str]
    shared: int
    sizes: tuple[int, int]

    @property
    def reason(self) -> str:
        (first, second), (left, right) = self.names, self.sizes
        return (
            f"「{first}」的作品清单有 {left} 部, 「{second}」有 {right} 部, 其中 {self.shared} 部相同: "
            "可能是 DMM 把同一个系列登记了两次, 需要人工确认"
        )


def overlapping_series(works: Mapping[str, Collection[str]]) -> list[SeriesOverlap]:
    """``works``: 本地系列名 → 清单里的番号. 返回大半重合的系列对, 按名字排序."""
    listed: dict[str, list[str]] = defaultdict(list)
    for name in sorted(works):
        for number in set(works[name]):
            listed[number].append(name)
    shared = Counter(pair for names in listed.values() for pair in combinations(names, 2))
    found: list[SeriesOverlap] = []
    for (first, second), count in sorted(shared.items()):
        sizes = (len(set(works[first])), len(set(works[second])))
        if count >= MIN_SHARED and count >= MIN_SHARE * min(sizes):
            found.append(SeriesOverlap((first, second), count, sizes))
    return found
