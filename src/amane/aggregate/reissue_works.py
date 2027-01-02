"""(fork) 认出再版作品 (用户 12-27: 再版不算「最近一部」, 清单 B-07). 纯函数, 不读库; 索引由 ``handlers/actor_work_index.py`` 按存着的演员页与库里影片建.

认再版的办法 (``WorkIndex.reissue``), 依次:

- e: 片名带再版字样 (``crawlers/editions._REISSUE_MARK``) 或集锦字样 (``_DIGEST_MARK``).
- a: avbase 收录关系: 被严格更早的作品收录, 或收录了比自己早 ``REISSUE_DAYS`` 天以上的作品. 被收录 / 收录的作品的日期依次用:
  关系条目自带 -> 索引里的发行日期 -> 分段作品的母作品 (作品号后多两位数字或一个字母). 同一天的收录关系记「查不到」.
- b: 仍查不到时按同一番号前缀、相同位数的编号推断先后 (编号小的不晚于编号大的); 两侧相邻的日期对不上时取较晚的那个当上限.
- c: 仍「查不到」时, 同前缀里查得明的收录关系 ``actor_scraping.recut_prefix_ratio`` 以上是切自旧作 (至少 ``recut_prefix_min_samples`` 例), 按再版算.
- d: 同前缀里上面认出的再版占 ``reissue_prefix_ratio`` 以上 (认出的至少 ``reissue_prefix_min_works`` 部), 这个前缀其余作品也不作依据.
- f: 来源写了母片 (``parents``), 母片的日期各处都查不到、也不在任何已收的作品表里: 按切自母片算. 比它晚的合集收了它并署着她时会列在她的演员页上,
  这样的母片只能是更早的. 母片的发售日先按范围夹一次 (``_source_range``: 资料页作品表写着的本号日期, 否则同前缀两侧已知日期的
  编号): 两侧都晚于子片的不算母片, 范围早于子片、夹在两边或两侧对不上的照上面的推断. 除外 (分不出哪边是母片): 母片前缀查得明的关系里比子片晚的居多 (合集前缀); 两个前缀互有收录 (母片前缀的作品
  也写着被子片前缀收录); 母片只能晚于子片. 只作用于这一部, 不计入 c / d 的前缀统计.

母片不在任何作品表里、只在总集编来源库查到发行日期且是单人作品的, 切片上的署名按母片的日期算进使用时间 (``source_work``).

日期除了作品表与库里影片, 还查 ``add_dates`` 给的 (总集编来源库、系列目录): 只当日期用, 不进前缀统计.
``add_listed_dates`` 给的 (资料页作品表) 只用来给 f 的母片夹范围, 不参与别的认法.

重新上架 (``first_released``): 同一番号、片名对得上的作品, ``add_titled_releases`` 给的某处发行日期早 ``repost_days`` 天 (设置 ``actor_scraping.repost_gap_days``) 以上时,
这部作品的使用时间按最早的那个日期算 (晚的是重新上架); 不改是不是再版的判定.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from ..crawlers.actor.avbase_credits import REISSUE_DAYS, WorkRecord
from ..crawlers.editions import has_reissue_mark
from ..crawlers.parsing import fold_number
from ..utils.film_page_date import same_title
from .tunables import actor_settings

__all__ = ["WorkIndex", "WorkRecord"]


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
        self._thresholds: tuple[float, int, float, int] | None = None  # 上次算结论用的四个设置值
        self._external: dict[str, date] = {}
        self._external_solo: set[str] = set()
        self._external_series: dict[str, tuple[str, int, int]] = {}
        self._listed: dict[str, tuple[str, date]] = {}  # 资料页作品表: 作品键 -> (番号, 日期)
        self._bounds: dict[tuple[str, int], tuple[list[int], list[date]]] = {}
        self._titled: defaultdict[str, set[tuple[date, str]]] = defaultdict(set)
        self.repost_days = 200  # 按设置改 (``handlers/actor_work_index.py``)
        self.period_gap_days = 365  # 同上, 只给 ``latest_stage_name.name_usage`` 用
        self._from_source: dict[str, str] = {}  # 作品键 -> 按 f 认出的母片号
        self.add(records)

    def add_dates(self, dates: Mapping[str, date], solo: Collection[str] = ()) -> None:
        """只有发行日期的作品 (总集编来源库、系列目录): 同号取较早的; ``solo``: 其中知道只有一位出演者的."""
        self._external_solo.update(fold_number(number) for number in solo)
        for number, day in dates.items():
            key = fold_number(number)
            if key and (key not in self._external or day < self._external[key]):
                self._external[key] = day
                self._stale = True
                if (series := _series_of(number)) is not None:
                    self._external_series[key] = series

    def add_listed_dates(self, dates: Mapping[str, date]) -> None:
        """资料页作品表写着的发行日期, 只给母片夹范围 (同号取较早的)."""
        for number, day in dates.items():
            key = fold_number(number)
            if key and (key not in self._listed or day < self._listed[key][1]):
                self._listed[key] = (number, day)
                self._stale = True

    def add_titled_releases(self, rows: Iterable[tuple[str, date, str]]) -> None:
        """各来源写的 ``(番号, 发行日期, 片名)``, 只给 ``first_released`` 用."""
        for number, day, title in rows:
            if (key := fold_number(number)) and title:
                self._titled[key].add((day, title))

    def first_released(self, number: str, day: date) -> date:
        """署名记在 ``day`` 的这部作品实际最早哪天发行: 别处同片名的日期早 ``repost_days`` 天以上时取最早的, 否则 ``day``."""
        key = fold_number(number)
        if (entry := self._works.get(key)) is None:
            return day
        title = entry.record.title
        earliest = min((d for d, other in self._titled.get(key, ()) if same_title(title, other)), default=day)
        return earliest if (day - earliest).days >= self.repost_days else day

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

    def source_work(self, number: str) -> tuple[str, date] | None:
        """重发 / 切片的原片与它的发行日期 (清单 B-07: 按原片的发行日期算), 只给不在任何作品表里 (自己没参与使用时间) 且发售得更早的;
        有几部取最早的. 日期用收录关系条目写着的; 没写时只认别处查得到日期、又知道是单人作品的."""
        entry = self._works.get(fold_number(number))
        if entry is None or entry.record.released is None:
            return None
        found = [
            (day, mother)
            for mother, given in entry.record.parents
            if (key := fold_number(mother)) not in self._works
            and (day := given or (self._external.get(key) if key in self._external_solo else None)) is not None
            and day < entry.record.released
        ]
        if not found:
            return None
        day, mother = min(found)
        return mother, day

    def maker(self, number: str) -> str:
        entry = self._works.get(fold_number(number))
        return entry.record.maker if entry is not None else ""

    def title(self, number: str) -> str:
        entry = self._works.get(fold_number(number))
        return entry.record.title if entry is not None else ""

    def contained(self, number: str) -> frozenset[str]:
        """来源写明这部作品收录的作品号 (经 ``fold_number``)."""
        entry = self._works.get(fold_number(number))
        return frozenset(fold_number(child) for child, _ in entry.record.children) if entry is not None else frozenset()

    def reissue(self, number: str) -> str | None:
        """这部作品是再版 / 所在前缀多为再版 (不作依据) 的理由; 认不出是再版时 ``None``. 索引里没有这个作品号时只能看前缀."""
        self._prepare()
        key = fold_number(number)
        verdict = self._verdicts.get(key)
        if verdict is True:
            return "再版"
        if (mother := self._from_source.get(key)) is not None:
            after, before = self._source_range(mother)
            if after is None and before is None:
                return f"来源写明切自 {mother} (母片日期查不到)"
            span = str(after) if after == before else f"{after or '?'} 至 {before or '?'}"
            return f"来源写明切自 {mother} (母片发售日按已知编号在 {span})"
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
        cfg = actor_settings()
        thresholds = (
            cfg.recut_prefix_ratio,
            cfg.recut_prefix_min_samples,
            cfg.reissue_prefix_ratio,
            cfg.reissue_prefix_min_works,
        )
        # 索引进程内共享: 作品没变、只改了设置时也要重算
        if not self._stale and thresholds == self._thresholds:
            return
        self._stale = False
        self._thresholds = thresholds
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
        self._cut = {
            p
            for p, v in related.items()
            if len(v) >= cfg.recut_prefix_min_samples and sum(v) >= cfg.recut_prefix_ratio * len(v)
        }
        self._reissue_prefix = {
            p
            for p, n in reissued.items()
            if n >= cfg.reissue_prefix_min_works and n >= cfg.reissue_prefix_ratio * total[p]
        }
        compiling = self._compiling_prefixes()
        listed = {
            (child[0], parent[0])
            for entry in self._works.values()
            if (child := _series_of(entry.record.number.upper())) is not None
            for number, _ in entry.record.parents
            if (parent := _series_of(number.upper())) is not None
        }
        self._from_source = {
            key: mother
            for key, entry in self._works.items()
            if self._verdicts[key] is not True and (mother := self._unlisted_source(entry.record, compiling, listed))
        }

    def _compiling_prefixes(self) -> set[str]:
        """查得明的收录关系里, 作为母片一方多半比子片发售得晚的前缀: 是后来收录原片的合集, 不是母片."""
        later: defaultdict[str, int] = defaultdict(int)
        earlier: defaultdict[str, int] = defaultdict(int)
        for entry in self._works.values():
            record = entry.record
            if record.released is None:
                continue
            for number, given in record.parents:
                day = self._released(number, given)
                series = _series_of(number.upper())
                if day is None or series is None or day == record.released:
                    continue
                (later if day > record.released else earlier)[series[0]] += 1
        return {prefix for prefix, count in later.items() if count > earlier[prefix]}

    def _unlisted_source(self, record: WorkRecord, compiling: set[str], listed: set[tuple[str, str]]) -> str | None:
        """f: 这部作品的母片里日期查不到、又不像后来的合集的那个."""
        if record.released is None:
            return None
        own = _series_of(record.number.upper())
        for number, given in record.parents:
            if self._released(number, given) is not None or _is_part_of(number, record.number):
                continue
            series = _series_of(number.upper())
            if series is not None and series[0] in compiling:
                continue
            if series is not None and own is not None and series[0] != own[0] and (series[0], own[0]) in listed:
                continue
            after, before = self._source_range(number)
            if after is None or after <= record.released or (before is not None and before <= record.released):
                return number
        return None

    def _build_series(self) -> None:
        found: defaultdict[tuple[str, int], list[tuple[int, date]]] = defaultdict(list)
        for entry in self._works.values():
            if entry.series is not None and entry.record.released is not None:
                found[entry.series[:2]].append((entry.series[2], entry.record.released))
        self._dates = {}
        for group, listed in found.items():
            listed.sort()
            self._dates[group] = ([n for n, _ in listed], [d for _, d in listed])
        self._build_bounds(found)

    def _build_bounds(self, found: Mapping[tuple[str, int], list[tuple[int, date]]]) -> None:
        """给母片夹范围用的编号-日期表: 作品表的日期, 加只有日期的来源 (同号以作品表为准, 其次取较早的)."""
        known: defaultdict[tuple[str, int], dict[int, date]] = defaultdict(dict)
        others = [(series, self._external[key]) for key, series in self._external_series.items()]
        others += [(series, day) for number, day in self._listed.values() if (series := _series_of(number.upper()))]
        for series, day in others:
            group = known[series[:2]]
            group[series[2]] = min(day, group.get(series[2], day))
        for group_key, listed in found.items():
            known[group_key].update(listed)
        self._bounds = {
            group_key: (sorted(dated), [dated[number] for number in sorted(dated)])
            for group_key, dated in known.items()
        }

    def _source_range(self, number: str) -> tuple[date | None, date | None]:
        """母片发售日的范围 (不早于, 不晚于): 本号有日期时两端相同, 否则取同前缀两侧最近的已知编号; 没有的一端为 ``None``."""
        if (listed := self._listed.get(fold_number(number))) is not None:
            return listed[1], listed[1]
        series = _series_of(number.upper())
        if series is None or (known := self._bounds.get(series[:2])) is None:
            return None, None
        numbers, days = known
        below = bisect_left(numbers, series[2])
        above = bisect_right(numbers, series[2])
        return (days[below - 1] if below else None), (days[above] if above < len(numbers) else None)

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
        if (day := self._external.get(fold_number(number))) is not None:
            return day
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
