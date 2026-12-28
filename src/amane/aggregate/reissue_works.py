"""(fork) 认出再版作品 (用户 12-27: 再版不算「最近一部」, 清单 B-07). 纯函数, 不读库; 索引由 ``handlers/actor_work_index.py`` 按存着的演员页与库里影片建.

认再版的办法 (``WorkIndex.reissue``), 依次:

- e: 片名带再版字样 (``crawlers/editions._REISSUE_MARK``) 或集锦字样 (``_DIGEST_MARK``).
- a: avbase 收录关系: 被严格更早的作品收录, 或收录了比自己早 ``REISSUE_DAYS`` 天以上的作品. 被收录 / 收录的作品的日期依次用:
  关系条目自带 -> 索引里的发行日期 -> 分段作品的母作品 (作品号后多两位数字或一个字母). 同一天的收录关系记「查不到」.
- b: 仍查不到时按同一番号前缀、相同位数的编号推断先后 (编号小的不晚于编号大的); 两侧相邻的日期对不上时取较晚的那个当上限.
- c: 仍「查不到」时, 同前缀里查得明的收录关系 ``CUT_RATIO`` 以上是切自旧作 (至少 ``CUT_SAMPLES`` 例), 按再版算.
- d: 同前缀里上面认出的再版占 ``PREFIX_SHARE`` 以上 (认出的至少 ``PREFIX_REISSUES`` 部), 这个前缀其余作品也不作依据.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from ..crawlers.actor.avbase_credits import REISSUE_DAYS, WorkRecord
from ..crawlers.editions import has_reissue_mark
from ..crawlers.parsing import fold_number

__all__ = ["CUT_RATIO", "CUT_SAMPLES", "PREFIX_REISSUES", "PREFIX_SHARE", "WorkIndex", "WorkRecord"]

CUT_RATIO = 0.9
CUT_SAMPLES = 5
PREFIX_SHARE = 0.5
PREFIX_REISSUES = 10

_SERIES = re.compile(r"^(?P<prefix>.+?)-(?P<digits>\d+)$")
_DIGEST_MARK = re.compile(r"ダイジェスト|総集編|総集篇|傑作選|名場面")
_PART = re.compile(r"^(?P<whole>.*?\d{3,})(?:-?\d{2}|[A-Z])$")


@dataclass(frozen=True)
class _Entry:
    record: WorkRecord
    series: tuple[str, int, int] | None  # (前缀, 位数, 编号)


def _series_of(number: str) -> tuple[str, int, int] | None:
    found = _SERIES.match(number.upper())
    return None if found is None else (found["prefix"], len(found["digits"]), int(found["digits"]))


class WorkIndex:
    """作品号 -> 发行日期 / 片名 / 片商 / 收录关系; 同一作品来自多页时合并."""

    def __init__(self, records: Iterable[WorkRecord] = ()) -> None:
        self._works: dict[str, _Entry] = {}
        self._stale = True
        self._dates: dict[tuple[str, int], tuple[list[int], list[date]]] = {}
        self._verdicts: dict[str, bool | None] = {}
        self._cut: set[str] = set()
        self._reissue_prefix: set[str] = set()
        self.add(records)

    def add(self, records: Iterable[WorkRecord]) -> None:
        for record in records:
            key = fold_number(record.number)
            if not key:
                continue
            old = self._works.get(key)
            if old is not None:
                record = old.record.merged(record)
                if record == old.record:
                    continue
            self._works[key] = _Entry(record, _series_of(record.number))
            self._stale = True

    def __len__(self) -> int:
        return len(self._works)

    def maker(self, number: str) -> str:
        entry = self._works.get(fold_number(number))
        return entry.record.maker if entry is not None else ""

    def title(self, number: str) -> str:
        entry = self._works.get(fold_number(number))
        return entry.record.title if entry is not None else ""

    def reissue(self, number: str) -> str | None:
        """这部作品是再版 / 所在前缀多为再版 (不作依据) 的理由; 认不出是再版时 ``None``. 索引里没有这个作品号时只能看前缀."""
        self._prepare()
        key = fold_number(number)
        verdict = self._verdicts.get(key)
        if verdict is True:
            return "再版"
        series = self._works[key].series if key in self._works else _series_of(number.upper())
        prefix = series[0] if series is not None else None
        if prefix is None:
            return None
        if key in self._verdicts and verdict is None and prefix in self._cut:
            return "同前缀的收录关系几乎都是切自旧作"
        if prefix in self._reissue_prefix:
            return "同前缀多为再版"
        return None

    def _prepare(self) -> None:
        if not self._stale:
            return
        self._stale = False
        self._build_series()
        self._verdicts = {key: self._verdict(entry) for key, entry in self._works.items()}
        related: defaultdict[str, list[bool]] = defaultdict(list)
        total: defaultdict[str, int] = defaultdict(int)
        reissued: defaultdict[str, int] = defaultdict(int)
        for key, entry in self._works.items():
            if entry.series is None:
                continue
            prefix = entry.series[0]
            verdict = self._verdicts[key]
            total[prefix] += 1
            reissued[prefix] += verdict is True
            if (entry.record.parents or entry.record.children) and verdict is not None:
                related[prefix].append(verdict)
        self._cut = {p for p, v in related.items() if len(v) >= CUT_SAMPLES and sum(v) >= CUT_RATIO * len(v)}
        self._reissue_prefix = {p for p, n in reissued.items() if n >= PREFIX_REISSUES and n >= PREFIX_SHARE * total[p]}

    def _build_series(self) -> None:
        found: defaultdict[tuple[str, int], list[tuple[int, date]]] = defaultdict(list)
        for entry in self._works.values():
            if entry.series is not None and entry.record.released is not None:
                found[entry.series[:2]].append((entry.series[2], entry.record.released))
        self._dates = {}
        for group, listed in found.items():
            listed.sort()
            self._dates[group] = ([n for n, _ in listed], [d for _, d in listed])

    def _not_later_than(self, number: str) -> date | None:
        """按同前缀同位数的编号推断: 这个作品不晚于哪一天; 推不出 (或有反向证据) 时 ``None``."""
        series = _series_of(number.upper())
        if series is None or (known := self._dates.get(series[:2])) is None:
            return None
        numbers, days = known
        above = bisect_right(numbers, series[2])
        if above >= len(numbers):
            return None
        below = bisect_left(numbers, series[2])
        # 紧挨着往后的那部; 前一部反而更晚 (编号和日期对不上) 时取两者里较晚的, 宁可推得松
        return max(days[above], days[below - 1]) if below else days[above]

    def _released(self, number: str, given: date | None) -> date | None:
        if given is not None:
            return given
        entry = self._works.get(fold_number(number))
        if entry is not None and entry.record.released is not None:
            return entry.record.released
        if (part := _PART.match(number.upper())) is not None:
            whole = self._works.get(fold_number(part["whole"]))
            if whole is not None:
                return whole.record.released
        return None

    def _verdict(self, entry: _Entry) -> bool | None:
        """是不是再版; 只因收录关系查不到日期而认不出时 ``None``."""
        record = entry.record
        if has_reissue_mark(record.title) or _DIGEST_MARK.search(record.title):
            return True
        if not record.parents and not record.children:
            return False
        when = record.released
        if when is None:
            return None
        unknown = False
        for number, given in record.parents:
            if (day := self._released(number, given)) is not None:
                if day < when:
                    return True
                unknown = unknown or day == when
            elif (bound := self._not_later_than(number)) is not None and bound < when:
                return True
            else:
                unknown = True
        for number, given in record.children:
            if (day := self._released(number, given)) is not None:
                if (when - day).days > REISSUE_DAYS:
                    return True
                unknown = unknown or (day == when and not _is_part_of(number, record.number))
            elif (bound := self._not_later_than(number)) is not None and (when - bound).days > REISSUE_DAYS:
                return True
            elif not _is_part_of(number, record.number):
                unknown = True
        return None if unknown else False


def _is_part_of(number: str, whole: str) -> bool:
    found = _PART.match(number.upper())
    return found is not None and fold_number(found["whole"]) == fold_number(whole)
