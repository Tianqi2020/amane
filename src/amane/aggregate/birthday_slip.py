"""(fork) 同一个生日在各站的不同写法 (纯函数, 无 I/O): 错开一天, 或只差年份.

javdatabase、javstash、stashdb、xslist (``EARLY_DAY_SITES``) 的生日常比原站早一天 (日本时间的零点换成世界时就成了前一天, 所以只会早, 不会晚); 同一个月日配不同年份的, 是本人公布过不同年份.
两种都不是两个人:

1. **弱页面照常计票** (``agreeing_sites``): 弱页面 (只凭名字采用, 见 ``actor_identity.weak_sites``) 的生日不计票是怕写的是另一个人; 日期与某个作品核对通过的
   页面相同、只差一天或只差年份, 就不是另一个人. 否则核对通过的只有抄录站一家时, 它写错的日期会盖过别的站一致的日期.
2. **弱页面打平时看作品核对通过的页面** (``widest_backed``): 最高档里打平的几方都只有弱页面时, 先比各方有多少核对通过的来源组, 再看页面主名与资料来源顺序.
   先不看年份, 只比月日 (同样容许错开一天), 一样多再只看同一年的 (取哪一年).
3. **早一天的让给后一天** (``better_day``): 计票选出的日期, 后一天有更多来源组写时取后一天. 档次高的站也会早一天, 这里不比档次.
4. **占位日期的前一天仍是占位** (``slipped_placeholders``): 别的站写着占位日期 (11-30), 这个站写它的前一天 (11-29), 按第 3 条该取占位那天的, 同样不能当确切日期.
5. **核对通过的都只是转一手时, 多家一致的弱页面也计票** (``outnumbering_sites``): 核对通过的页面若和她库里的片一部都不重合, 只是作品表与别的页面重合,
   它的生日并不比以她的名字为主名的页面可靠.
6. **计票时错开一天的算同一个日期** (``pooled_days``): 同一个生日拆成相邻两天各得一票, 会输给只有一家写的另一个日期. 并票只用来定是哪一个生日, 取哪一天仍按上面几条.
7. **xslist 先挪后计票** (``shifted_birthday``, Q538, 用户 12-31 批准「先往后挪一天再算」): ``SHIFTED_SITES`` 的完整日期只在进生日计票时往后挪一天,
   以挪后的值计票; 第 3 条不再替它们挪第二次. (Q538 第四轮) 挪一天只用在计票: 判占位 (第 4 条、各站占位表、单一来源的 1 月 1 日) 和拿生日认人
   (第 1、5 条, ``actor_identity`` 的身份核对) 都按页面原值, 占位表是按页面原值统计的, 挪后的月日在表里认不出; 降过精度的不挪
   (``birthday_precision.shift_survivors``).

``given`` 都是 取值 -> 给出它的站点 (``FieldVote.candidates`` 的格式). 一个来源组一票, 写了几种就平分.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, timedelta
from fractions import Fraction

__all__ = [
    "SLIP_DAYS",
    "agreeing_sites",
    "better_day",
    "days_apart",
    "outnumbering_sites",
    "pooled_days",
    "shifted_birthday",
    "slipped_placeholders",
    "unshifted_birthday",
    "widest_backed",
]

SLIP_DAYS = 1
"""两个生日相差不超过这么多天, 按同一个日期错开处理."""

OUTNUMBERING_GROUPS = 2
"""弱页面里至少几个来源组写同一个月日, 才和转一手核对通过的页面一起计票: 只有一个来源的不采用."""


def days_apart(a: object, b: object) -> int | None:
    """两个生日相差的天数; 任一不是完整日期 (只有年份 ``1990`` 等) 读不出返回 ``None``."""
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days)
    except ValueError:
        return None


def _slips(a: object, b: object) -> bool:
    gap = days_apart(a, b)
    return gap is not None and gap <= SLIP_DAYS


def _same_month_day(a: str, b: str) -> bool:
    return days_apart(a, b) is not None and a[5:10] == b[5:10]


def _near_month_day(a: str, b: str) -> bool:
    return days_apart(a, b) is not None and _slips(f"2000{a[4:]}", f"2000{b[4:]}")


def agreeing_sites(
    weak: Collection[str],
    birthdays: Mapping[str, str | None],
    is_placeholder: Callable[[str, str], bool],
    group_of: Callable[[str], str],
) -> set[str]:
    """``weak`` 里生日与某个不在 ``weak`` 里的站是同一个日期的站. ``birthdays``: 站点 -> 页面上的生日; ``is_placeholder(站点, 生日)``: 月日是不是占位.

    占位的月日谁都一样, 对得上只说明年份相同: 只差年份时不算; 核对通过的页面有两个来源组写同一个确切日期时, 同一天也不算,
    除非它就是那个日期的前后一天."""
    checked = [(site, value) for site, value in birthdays.items() if site not in weak and value]
    exact: dict[str, set[str]] = defaultdict(set)
    for site, value in checked:
        if days_apart(value, value) is not None and not is_placeholder(site, value):
            exact[value].add(group_of(site))
    settled = {value for value, groups in exact.items() if len(groups) > 1}
    out: set[str] = set()
    for site in weak:
        value = birthdays.get(site)
        if not value:
            continue
        for other_site, other in checked:
            placeholder = is_placeholder(site, value) or is_placeholder(other_site, other)
            if (_slips(value, other) and not (placeholder and settled and other not in settled)) or (
                _same_month_day(value, other) and not placeholder
            ):
                out.add(site)
                break
    return out


def outnumbering_sites(
    weak: Collection[str],
    birthdays: Mapping[str, str | None],
    direct: Collection[str],
    is_placeholder: Callable[[str, str], bool],
    group_of: Callable[[str], str],
) -> set[str]:
    """``weak`` (主名就是她的弱页面) 里够 ``OUTNUMBERING_GROUPS`` 个来源组写着同一个月日 (容许错开一天、年份不同) 的站. 占位的月日不算.

    ``direct`` 是直接对上她的片的页面, 更可靠: 有一个写了确切生日就返回空, 写的是占位时只认同一年的."""
    checked = {site: value for site in direct if (value := birthdays.get(site))}
    if not all(is_placeholder(site, value) for site, value in checked.items()):
        return set()
    years = {value[:4] for value in checked.values()}
    exact = {
        site: value
        for site in weak
        if (value := birthdays.get(site)) and not is_placeholder(site, value) and (not years or value[:4] in years)
    }
    out: set[str] = set()
    for value in exact.values():
        same = {site for site, other in exact.items() if _near_month_day(value, other)}
        if len({group_of(site) for site in same}) >= OUTNUMBERING_GROUPS:
            out |= same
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
    """``values`` (打平的几个取值) 里 ``given`` 的来源组支持最多的: 先不看年份只比月日, 再比同一年的; 只差一天的算同一个取值. 都没有支持时全部返回."""
    ballots = _ballots(given, group_of).values()

    def support(value: str, backs: Callable[[str, str], bool]) -> Fraction:
        shares = (Fraction(sum(n for v, n in b.items() if v == value or backs(v, value)), b.total()) for b in ballots)
        return sum(shares, Fraction(0))

    ranked = {
        value: (support(value, lambda a, b: _slips(a, b) or _near_month_day(a, b)), support(value, _slips))
        for value in values
    }
    best = max(ranked.values())
    return {value for value in values if ranked[value] == best}


def pooled_days(days: Sequence[str], votes: Sequence[tuple[Fraction, ...]]) -> list[int]:
    """各取值 (``days``) 连同错开一天的那个 (前后都有时取票多的一边) 一起计票, 返回得票最多的几个取值的下标. ``votes``: 各取值的票数, 依次比较."""

    def pooled(i: int) -> tuple[Fraction, ...]:
        near = [votes[j] for j, day in enumerate(days) if j != i and _slips(days[i], day)]
        return max((tuple(a + b for a, b in zip(votes[i], other, strict=True)) for other in near), default=votes[i])

    ranked = [pooled(i) for i in range(len(days))]
    best = max(ranked)
    return [i for i, votes_of in enumerate(ranked) if votes_of == best]


EARLY_DAY_SITES = frozenset({"javdatabase", "javstash", "stashdb", "xslist"})
"""(fork) 生日常比原站早一天、从不晚一天的站."""

SHIFTED_SITES = frozenset({"xslist"})
"""(fork, Q538) ``EARLY_DAY_SITES`` 里生日进计票前就往后挪一天的站 (``shifted_birthday``); 其余几家仍按计票后的 ``better_day``."""


def shifted_birthday(site: str, value: str | None) -> str | None:
    """(fork, Q538) ``SHIFTED_SITES`` 的完整日期往后挪一天 (进计票之前); 别的站、只到年 / 年月、读不出的原样返回."""
    if site not in SHIFTED_SITES or not value or days_apart(value, value) is None:
        return value
    return (date.fromisoformat(value[:10]) + timedelta(days=SLIP_DAYS)).isoformat()


def unshifted_birthday(site: str, value: str | None) -> str | None:
    """(fork, Q538 第四轮) ``shifted_birthday`` 的反过来: 计票候选里 ``SHIFTED_SITES`` 的完整日期换回页面原值 (往前一天), 其余原样返回."""
    if site not in SHIFTED_SITES or not value or days_apart(value, value) is None:
        return value
    return (date.fromisoformat(value[:10]) - timedelta(days=SLIP_DAYS)).isoformat()


def better_day(
    winner: str,
    given: Mapping[str, Collection[str]],
    group_of: Callable[[str], str],
    confirmed: Collection[str] = (),
    *,
    shifted: Collection[str] = SHIFTED_SITES,
) -> str:
    """``winner`` 的后一天写的来源组更多时返回后一天, 否则返回 ``winner``. 组数相同依次看站数、作品核对通过的站 (``confirmed``) 数.
    (fork) 写 ``winner`` 的全是常早一天的站、写后一天的有别的站时, 直接取后一天.
    ``shifted`` (fork, Q538): ``given`` 里已先挪过一天的站 (计票候选里是 ``SHIFTED_SITES``), 不再当常早一天的站; ``given`` 是页面原值时传空."""
    if days_apart(winner, winner) is None:
        return winner
    later = (date.fromisoformat(winner) + timedelta(days=SLIP_DAYS)).isoformat()
    if not given.get(later):
        return winner
    earlier = set(given.get(winner, ()))
    early = EARLY_DAY_SITES - frozenset(shifted)  # (fork, Q538) 已先挪过的不再挪
    if earlier and earlier <= early and set(given[later]) - early:
        return later
    ballots = _ballots({day: given.get(day, ()) for day in (winner, later)}, group_of).values()

    def support(day: str) -> tuple[Fraction, int, int]:
        sites = given.get(day, ())
        share = sum((Fraction(b[day], b.total()) for b in ballots), Fraction(0))
        return share, len(sites), sum(site in confirmed for site in sites)

    return later if support(later) > support(winner) else winner


def slipped_placeholders(
    birthdays: Mapping[str, str | None],
    demoted: Mapping[str, tuple[str, str]],
    group_of: Callable[[str], str],
    confirmed: Collection[str] = (),
) -> dict[str, tuple[str, str]]:
    """写着别的站占位日期前一天的生日: 站点 -> (原值, 降精度后的值). ``demoted`` 是已按占位降过精度的站, 格式相同.
    (fork, Q538 第四轮) ``birthdays`` 是页面原值 (没挪过): 常早一天的站都按早一天看, 含 ``SHIFTED_SITES``."""
    given: dict[str, list[str]] = defaultdict(list)
    for site, value in birthdays.items():
        if value:
            given[value].append(site)
    lowered = dict(demoted.values())
    out: dict[str, tuple[str, str]] = {}
    for site, value in birthdays.items():
        if not value or site in demoted:
            continue
        day = better_day(value, given, group_of, confirmed, shifted=())
        if day != value and day in lowered:
            out[site] = (value, lowered[day])
    return out
