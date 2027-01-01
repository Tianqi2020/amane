"""生日占位日期: 按站统计识别 + 降精度 (纯函数, 无 I/O).

起因: 有的站对只知道年份的人写成固定的「月-日」(minnano 是 11 月 30 日), 对只知道年月的人写成固定的「日」(多半是 30 号),
wikipedia 只知道年份时写 ``YYYY-01-01``. 抄这些站的站 (avbase / javdatabase / avwiki_perfect / sougouwiki) 会一起带上同样的假日期,
所以多个站「一致」不能当作确切日期的证据.

规则:

1. **数据驱动识别每站的占位写法** (``detect_placeholders``): 按站统计全部完整生日的「月-日」与「日」分布.
   某个「月-日」出现次数 >= 均匀分布期望的 ``md_factor`` 倍且不少于 ``min_count`` 次 -> 该站「只知道年份」的占位;
   某个「日」(各月都写同一个日号, 不是某一天扎堆) >= 期望的 ``day_factor`` 倍且不少于 ``min_count`` 次 -> 该站「只知道年月」的占位 (细则见 ``detect_placeholders``).
   站点样本少于 ``min_sample`` 的不判. 设置里可手工补充 (``manual``). 不写死任何日期.
2. **命中占位的值降精度** (``PlaceholderTable.demote``): 整个月日是占位 -> ``YYYY``; 只有日是占位 -> ``YYYY-MM``.
   降精度的值只参与年份 (年月) 的表决, 不参与完整日期的表决 (``actor_identity._vote_birthday_partial``).
   库里留着的旧值同样降 (``demote_kept``).
3. **最终取值**: 只有某个来源给出的、不是占位的确切日期, 且年份与表决出的年份一致才写完整日期; 否则只存年份 (或年月), 不编月日.

精度编码在字符串里: ``YYYY-MM-DD`` (day) / ``YYYY-MM-00`` (month) / ``YYYY-00-00`` (year), 00 表示不知道, 见 ``utils.dates.date_precision``.
不拿年龄取舍生日: 生日只用来核对是不是同一个人.
"""

from __future__ import annotations

import calendar
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta

from ..utils.dates import date_precision
from .birthday_slip import EARLY_DAY_SITES, SHIFTED_SITES, shifted_birthday  # (fork)

__all__ = [
    "KIND_DAY",
    "KIND_MONTH_DAY",
    "PlaceholderConfig",
    "PlaceholderEntry",
    "PlaceholderTable",
    "demote_kept",
    "demote_value",
    "detect_placeholders",
    "lone_new_year",
    "new_year_reduced",
    "shift_survivors",
    "table_from_entries",
]

KIND_MONTH_DAY = "month_day"
"""整个「月-日」是占位 (只知道年份)."""
KIND_DAY = "day"
"""只有「日」是占位 (只知道年月)."""

_YEAR_DAYS = 365.25


@dataclass(frozen=True)
class PlaceholderConfig:
    md_factor: float = 5.0
    day_factor: float = 2.5
    min_sample: int = 200
    min_count: int = 8
    inherit_min_sample: int = 50
    """(fork, 审计 P1) 样本至少这么多的站 (av_league ...) 自己判不出来时, 沿用别的站已判出的占位写法 (见 ``_inherited_entries``)."""
    inherit_min_count: int = 3
    """沿用时, 该站自己写这个日期的人数至少这么多 (且达到该站期望的 ``md_factor`` / ``day_factor`` 倍)."""


@dataclass(frozen=True)
class PlaceholderEntry:
    site: str
    kind: str
    value: str
    """``MM-DD`` (``month_day``) 或 ``DD`` (``day``)."""
    count: int
    sample: int
    expected: float
    """均匀分布下的期望次数 (手工补充的为 0)."""
    origin: str = "auto"
    """``auto`` 统计得出 / ``manual`` 设置里手工补充."""


@dataclass(frozen=True)
class PlaceholderTable:
    """各站的占位写法 (站点 -> 月-日集合 / 日集合)."""

    month_days: Mapping[str, frozenset[str]] = field(default_factory=dict)
    days: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.month_days or self.days)

    def precision_of(self, site: str, value: str | None) -> str | None:
        """这个站给出的完整日期在该站的占位写法下实际只有多高的精度 (``year`` / ``month`` / ``day``); 读不出返回 ``None``."""
        if date_precision(value) != "day" or value is None:
            return date_precision(value)
        if value[5:10] in self.month_days.get(site, ()):
            return "year"
        if value[8:10] in self.days.get(site, ()):
            return "month"
        return "day"

    def demote(self, site: str, value: str | None) -> str | None:
        return demote_value(self, site, value)

    def unwitnessed(self, site: str, value: str) -> bool:
        """(fork) 这个完整日期不能当独立佐证: 在本站是占位写法, 或月-日在任一站是占位写法.

        抄录站只抄到一部分占位日期, 自己的分布凑不到判定倍数, 写着同一个占位日期不算另一个来源核实过."""
        return self.demote(site, value) != value or any(value[5:10] in found for found in self.month_days.values())


def demote_value(table: PlaceholderTable, site: str, value: str | None) -> str | None:
    """命中该站占位写法的完整日期降精度; 其它原样."""
    precision = table.precision_of(site, value)
    if value is None or precision in (None, "day") or date_precision(value) != "day":
        return value
    return f"{value[:4]}-00-00" if precision == "year" else f"{value[:7]}-00"


def demote_kept(table: PlaceholderTable, value: str, given: Mapping[str, str | None], origin_site: str) -> str:
    """库里留着的完整生日降精度: 给出同一日期的每个站 (``given``: 站点 -> 生日) 都把它当占位写时才降, 有一个站不是占位就原样返回.

    计票冲突、没有票或只剩年份时库内值会留下, 不降的话占位日期就一直当成确切日期. 没有站再给出它时按当初的来源 ``origin_site`` 判."""
    sites = [site for site, birthday in given.items() if birthday == value] or [origin_site]
    reduced = {demote_value(table, site, value) or value for site in sites}
    return value if value in reduced else min(reduced)


def lone_new_year(birthdays: Mapping[str, str | None], group_of: Callable[[str], str]) -> dict[str, str]:
    """(fork, 要求清单 B-11 / R-01) 只有一个独立来源写的 ``YYYY-01-01``: 站点 -> 该值.

    1 月 1 日是只知道年份时的占位写法, 样本小的站靠按站统计判不出来 (tmdb). 单一来源允许采用的前提是不是占位, 所以它单独写着时
    只算到年份 (``new_year_reduced``); 另一个独立来源写着同一天时照常. 常早一天的站 (``EARLY_DAY_SITES``) 写的它前一天是同一个占位."""
    groups: dict[str, set[str]] = defaultdict(set)
    for site, value in birthdays.items():
        if value and date_precision(value) == "day" and value[5:10] == "01-01":
            groups[value].add(group_of(site))
    lone = {site: value for site, value in birthdays.items() if value and len(groups.get(value, ())) == 1}
    eves = {(date.fromisoformat(value) - timedelta(days=1)).isoformat() for value in lone.values()}
    for eve in eves:
        writers = {site for site, value in birthdays.items() if value == eve}
        if writers <= EARLY_DAY_SITES:
            lone |= dict.fromkeys(writers, eve)
    return lone


def new_year_reduced(value: str) -> str:
    """(fork) ``lone_new_year`` 判出的值降到只有年份; 早一天的写法 (12-31) 取它后一天的年份."""
    day = date.fromisoformat(value)
    if (day.month, day.day) != (1, 1):
        day += timedelta(days=1)
    return f"{day.year:04d}-00-00"


def shift_survivors(
    written: Mapping[str, str | None], demoted: Collection[str], group_of: Callable[[str], str]
) -> dict[str, str]:
    """(fork, Q538 第四轮) 计票用的生日: ``SHIFTED_SITES`` 的完整日期往后挪一天, 站点 -> 计票用的值.

    ``written`` 是各页面的原值 (没挪过), 调用方已按原值判过占位 (各站占位表、别站占位日期的前一天、单一来源的 1 月 1 日), 降过精度的站
    (``demoted``) 不挪: 占位表是按页面原值统计的, 挪后的月日 (11-29 挪成 11-30) 在表里认不出, 不能让占位写法变成确切日期.
    挪后成了只有它一个来源写的 1 月 1 日的 (原值 12-31), 与别的站一样只算到年份 (``lone_new_year``)."""
    moved: dict[str, str] = {}
    for site in sorted(SHIFTED_SITES):
        value = written.get(site)
        day = shifted_birthday(site, value)
        if site not in demoted and day and day != value:
            moved[site] = day
    if not moved:
        return {}
    lone = lone_new_year({**written, **moved}, group_of)
    return {site: new_year_reduced(day) if lone.get(site) == day else day for site, day in moved.items()}


def _expected_md_share(month_day: str) -> float:
    return (0.25 if month_day == "02-29" else 1.0) / _YEAR_DAYS


def _expected_day_share(day: int) -> float:
    months = sum(1 for m in range(1, 13) if day <= calendar.monthrange(2001, m)[1])
    if day == 29:
        months += 0.25  # 闰年的 2 月
    return months / _YEAR_DAYS


def detect_placeholders(
    samples: Mapping[str, Iterable[str]], config: PlaceholderConfig | None = None
) -> list[PlaceholderEntry]:
    """``samples``: 站点 -> 该站全部快照里的生日 (只看完整的 ``YYYY-MM-DD``, 别的精度忽略). 返回各站判出的占位写法.

    1. 「日」: 某个日号 (如 30) 的出现次数, 去掉其中最多的那一个月-日之后, 仍 >= 均匀分布期望的 ``day_factor`` 倍且不少于 ``min_count`` 次
       -> 只知道年月的占位 (各月都写同一个日号, 不是某一天扎堆).
    2. 「月-日」: 出现次数 >= 期望的 ``md_factor`` 倍且不少于 ``min_count`` 次 -> 只知道年份的占位.
       期望是均匀分布; 所在日号已判为占位时, 期望取「同日号其它月-日的平均」(那一天的高是日号占位带出来的, 不再另判).
    站点完整生日少于 ``min_sample`` 的不单独判, 见 ``_inherited_entries``.
    """
    cfg = config or PlaceholderConfig()
    out: list[PlaceholderEntry] = []
    for site, values in samples.items():
        full = [v for v in values if date_precision(v) == "day"]
        total = len(full)
        if total < cfg.min_sample:
            continue
        by_md = Counter(v[5:10] for v in full)
        by_day: Counter[str] = Counter()
        top_md: dict[str, int] = defaultdict(int)
        months_of: dict[str, int] = defaultdict(int)
        for md, count in by_md.items():
            by_day[md[3:]] += count
            top_md[md[3:]] = max(top_md[md[3:]], count)
            months_of[md[3:]] += 1
        flagged_days: dict[str, float] = {}
        for day, count in by_day.items():
            expected = total * _expected_day_share(int(day))
            if count - top_md[day] >= cfg.min_count and count - top_md[day] >= cfg.day_factor * expected:
                flagged_days[day] = expected
                out.append(PlaceholderEntry(site, KIND_DAY, day, count, total, expected))
        for md, count in by_md.items():
            expected = total * _expected_md_share(md)
            day = md[3:]
            if day in flagged_days and months_of[day] > 1:
                expected = max(expected, (by_day[day] - count) / (months_of[day] - 1))
            if count >= cfg.min_count and count >= cfg.md_factor * expected:
                out.append(PlaceholderEntry(site, KIND_MONTH_DAY, md, count, total, expected))
    out.extend(_inherited_entries(samples, out, cfg))
    return sorted(out, key=lambda e: (e.site, e.kind, e.value))


def _inherited_entries(
    samples: Mapping[str, Iterable[str]], judged: list[PlaceholderEntry], cfg: PlaceholderConfig
) -> list[PlaceholderEntry]:
    """(fork, 审计 P1) 自己判不出来的站沿用别的站已判出的占位写法.

    抄录站 (minnano 的 11-30 被 wikipedia / wikidata / avbase / javstash ... 原样抄走) 里, 样本小的站 (av_league 有不到 300 个完整生日, 期望不到 1 次) 凑不够 ``min_count`` 次, 单独统计判不出来,
    但它们写的 11-30 同样是占位; 漏掉它们, 占位日期就会被当成「别的来源也这么写」的佐证, 交叉检验把真占位判成真生日.
    只沿用别的站已判出的值, 且该站自己写这个值的人数要足够多、远超均匀期望 (不凭一两个人推断)."""
    flagged_md = {e.value for e in judged if e.kind == KIND_MONTH_DAY}
    flagged_day = {e.value for e in judged if e.kind == KIND_DAY}
    done = {(e.site, e.kind, e.value) for e in judged}
    out: list[PlaceholderEntry] = []
    for site, values in samples.items():
        full = [v for v in values if date_precision(v) == "day"]
        total = len(full)
        if total < cfg.inherit_min_sample:
            continue
        by_md = Counter(v[5:10] for v in full)
        by_day: Counter[str] = Counter()
        top_md: dict[str, int] = defaultdict(int)
        for md, count in by_md.items():
            by_day[md[3:]] += count
            top_md[md[3:]] = max(top_md[md[3:]], count)
        for day in sorted(flagged_day):
            count = by_day[day] - top_md[day]
            expected = total * _expected_day_share(int(day))
            if (
                (site, KIND_DAY, day) not in done
                and count >= cfg.inherit_min_count
                and count >= cfg.day_factor * expected
            ):
                out.append(PlaceholderEntry(site, KIND_DAY, day, by_day[day], total, expected))
        for md in sorted(flagged_md):
            count = by_md[md]
            expected = total * _expected_md_share(md)
            if (
                (site, KIND_MONTH_DAY, md) not in done
                and count >= cfg.inherit_min_count
                and count >= cfg.md_factor * expected
            ):
                out.append(PlaceholderEntry(site, KIND_MONTH_DAY, md, count, total, expected))
    return out


def table_from_entries(entries: Iterable[PlaceholderEntry], manual: Iterable[str] = ()) -> PlaceholderTable:
    """自动统计的结果与设置里手工补充的 (每项 ``站点:MM-DD`` 或 ``站点:DD``) 合成查表用的结构."""
    month_days: dict[str, set[str]] = defaultdict(set)
    days: dict[str, set[str]] = defaultdict(set)
    for entry in entries:
        (month_days if entry.kind == KIND_MONTH_DAY else days)[entry.site].add(entry.value)
    for item in manual:
        site, _, rule = item.partition(":")
        rule = rule.strip()
        if len(rule) == 5 and rule[2] == "-":
            month_days[site.strip()].add(rule)
        elif rule.isdigit() and 1 <= int(rule) <= 31:
            days[site.strip()].add(f"{int(rule):02d}")
    return PlaceholderTable(
        {k: frozenset(v) for k, v in month_days.items()}, {k: frozenset(v) for k, v in days.items()}
    )
