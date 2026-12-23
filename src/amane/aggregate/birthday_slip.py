"""(fork) 同一个生日在各站的不同写法 (纯函数, 无 I/O): 错开一天, 或只差年份.

javdatabase、javstash、stashdb 的生日常比原站早一天 (换时区或抄录造成); 同一个月日配不同年份的, 是本人公布过不同年份. 两种都不是两个人:

1. **弱页面照常计票** (``agreeing_sites``): 弱页面 (只凭名字采用, 见 ``actor_identity.weak_sites``) 的生日不计票是怕写的是另一个人; 日期与某个作品核对通过的
   页面相同、只差一天或只差年份, 就不是另一个人. 否则核对通过的只有抄录站一家时, 它写错的日期会盖过别的站一致的日期.
2. **占位日期错开一天仍是占位** (``slipped_placeholders``): 别的站写着占位日期 (11-30), 这个站写它的前后一天 (11-29), 同样不能当确切日期.
3. **同档打平时看全部来源组** (``widest_backed``): 按资料来源顺序选出的取值, 在全部档次里支持的来源组比另一方少时, 取另一方.
4. **是哪一天按来源组数定, 不按档次** (``better_day``): 档次用来在不同说法之间取舍; 同一个日期写成前后两天时, 档次高的站也会错开, 以写的来源组多的一天为准.

``given`` 都是 取值 -> 给出它的站点 (``FieldVote.candidates`` 的格式). 一个来源组一票, 写了几种就平分.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from datetime import date
from fractions import Fraction

__all__ = ["SLIP_DAYS", "agreeing_sites", "better_day", "days_apart", "slipped_placeholders", "widest_backed"]

SLIP_DAYS = 1
"""两个生日相差不超过这么多天, 按同一个日期错开处理."""


def days_apart(a: object, b: object) -> int | None:
    """两个生日相差的天数; 任一不是完整日期 (只有年份 ``1990`` 等) 读不出返回 ``None``."""
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days)
    except ValueError:
        return None


def _slips(a: object, b: object) -> bool:
    gap = days_apart(a, b)
    return gap is not None and gap <= SLIP_DAYS


def agreeing_sites(
    weak: Collection[str], birthdays: Mapping[str, str | None], is_placeholder: Callable[[str, str], bool]
) -> set[str]:
    """``weak`` 里生日与某个不在 ``weak`` 里的站是同一个日期的站. ``birthdays``: 站点 -> 页面上的生日.

    只差年份时月日不能是占位 (``is_placeholder(站点, 生日)``): 占位的月日谁都一样, 对得上不说明是同一个人."""
    checked = [(site, value) for site, value in birthdays.items() if site not in weak and value]
    out: set[str] = set()
    for site in weak:
        value = birthdays.get(site)
        if not value:
            continue
        for other_site, other in checked:
            same_day = days_apart(value, other) is not None and value[5:10] == other[5:10]
            if _slips(value, other) or (
                same_day and not is_placeholder(site, value) and not is_placeholder(other_site, other)
            ):
                out.add(site)
                break
    return out


def slipped_placeholders(
    birthdays: Mapping[str, str | None], demoted: Mapping[str, tuple[str, str]]
) -> dict[str, tuple[str, str]]:
    """与别的站的占位日期只差一天的生日: 站点 -> (原值, 降精度后的值). ``demoted`` 是已按占位降过精度的站, 格式相同."""
    out: dict[str, tuple[str, str]] = {}
    for site, value in birthdays.items():
        if value is None or site in demoted:
            continue
        reduced = {low for raw, low in demoted.values() if _slips(value, raw)}
        if reduced:
            out[site] = (value, min(reduced))
    return out


def _ballots(given: Mapping[str, Collection[str]], group_of: Callable[[str], str]) -> dict[str, Counter[str]]:
    """每个来源组写的各取值: 来源组 -> 取值 -> 站数. 组里的原站 (与组同名) 也写了的只留原站的: 别的站是抄它抄错的."""
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for value, sites in given.items():
        for site in sites:
            out[group_of(site)][value] += 1
    for value, sites in given.items():
        out.update({site: Counter({value: 1}) for site in sites if group_of(site) == site})
    return out


def widest_backed(
    values: Collection[str], given: Mapping[str, Collection[str]], group_of: Callable[[str], str]
) -> set[str]:
    """``values`` (同档打平的几个取值) 里全部来源组支持最多的; 只差一天的算同一个取值."""
    ballots = _ballots(given, group_of).values()
    support = {
        value: sum(
            (Fraction(sum(n for v, n in b.items() if v == value or _slips(v, value)), b.total()) for b in ballots),
            Fraction(0),
        )
        for value in values
    }
    best = max(support.values())
    return {value for value in values if support[value] == best}


def better_day(
    winner: str,
    given: Mapping[str, Collection[str]],
    group_of: Callable[[str], str],
    confirmed: Collection[str] = (),
) -> str:
    """计票选出的 ``winner`` 前后 ``SLIP_DAYS`` 天内, 写的来源组更多的那一天. 组数相同依次看站数、作品核对通过的站 (``confirmed``) 数,
    仍相同或没有别的写法时返回 ``winner``."""
    near = {day: sites for day, sites in given.items() if _slips(day, winner)}
    if len(near) < 2:
        return winner
    ballots = _ballots(near, group_of)
    votes = {
        day: (
            sum((Fraction(b[day], b.total()) for b in ballots.values()), Fraction(0)),
            len(sites),
            sum(site in confirmed for site in sites),
        )
        for day, sites in near.items()
    }
    best = max(votes.values())
    return winner if votes.get(winner) == best else min(day for day, vote in votes.items() if vote == best)
