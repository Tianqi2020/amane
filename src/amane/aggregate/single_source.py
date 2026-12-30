"""(fork) 只有一个来源给出的人 (清单 B-23, 用户 12-27): 本片有没有官方名单、有没有认错人 / 曾用名的疑点. 纯函数, 不读库.

用户原话: 「如果信息源只有一个，那就采信（没有冲突的前提下）」; 「有名单的可以按照B-26来，没有名单的就要去看javdb的演员作品列表里面有没有
这部作品，是不是演员认错了，或者是曾用名，多角度进行判定。」判定本身在 ``rescue.judge_costar``: 作品表里有本片 (身份核对 ``CONFIRMED``) 压过这里的
疑点; 作品表里没有本片不单独算冲突.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, timedelta
from itertools import combinations

from .actor_merge import ActorEntity, is_role_name
from .cast_counter import may_be_same_name
from .cast_ruling import writing_key
from .given_name import given_only
from .name_strength import is_generic_name
from .rescue import CostarReason
from .tunables import actor_settings

__all__ = ["contested_seats", "off_era", "official_names_by_source", "other_evidence", "single_source_doubt"]

_WIKI_SITE = "sougouwiki_film"

_NOT_A_NAME = ("：", ":", "エキストラ")
"""署名里带这些的是编辑备注连着名字 (「栄川乃亜　エキストラ：真島かおる」), 不是一个人名."""


def official_names_by_source(
    lists: Sequence[tuple[str, Sequence[str]]], official_sites: frozenset[str]
) -> dict[str, list[str]]:
    """各来源名单 (来源键, 非男名字) 里官方来源给的; 只写名的官方署名不算官方名单 (与 ``costar_gate`` 同一口径)."""
    return {
        key: list(names)
        for key, names in lists
        if key.split(":", 1)[0] in official_sites and names and not given_only(list(names))
    }


def single_source_doubt(
    name: str,
    listed: Sequence[str],
    lists: Sequence[Sequence[str]],
    identity: Mapping[str, ActorEntity],
    same: Callable[[str, str], bool],
) -> CostarReason | None:
    """这个单一来源的署名有没有认错人 / 曾用名的疑点; 没有返回 ``None``.

    - 署名不是一个人名 (带编辑备注), 或像角色名而演员库里没有这个人: ``SINGLE_SOURCE``;
    - 与名单里某位可能是同一人 (名或读音对得上, ``cast_counter.may_be_same_name``, 写法含演员库里的曾用名): ``POSSIBLE_RENAME``.
      有任何一份来源名单把两个人并列写出时是两个人, 不算."""
    if any(mark in name for mark in _NOT_A_NAME):
        return CostarReason.SINGLE_SOURCE
    mine = identity.get(name)
    if (mine is None or not mine.ids) and is_role_name(name):
        return CostarReason.SINGLE_SOURCE

    def spellings(who: str) -> list[str]:
        entity = identity.get(who)
        return [who, *(entity.known_names if entity is not None else ())]

    for other in listed:
        if same(name, other):
            continue
        if any(any(same(name, a) for a in names) and any(same(other, b) for b in names) for names in lists):
            continue
        if may_be_same_name(name, spellings(name), other, spellings(other), writing_key):
            return CostarReason.POSSIBLE_RENAME
    return None


def off_era(entity: ActorEntity | None, release: str | None) -> bool:
    """演员库里有这个人 (唯一命中), 本片发行日比她已知最早作品早 ``actor_scraping.off_era_before_days`` 天以上, 或比已知最晚作品晚
    ``off_era_after_days`` 天以上 (中间没有已知作品; 门槛是我们定的). 已知日期见 ``get_actor_work_spans``; 缺日期不判."""
    if entity is None or entity.ambiguous or not entity.ids or not release:
        return False
    try:
        day = date.fromisoformat(release[:10])
        first = date.fromisoformat(entity.first_work) if entity.first_work else None
        last = date.fromisoformat(entity.last_work) if entity.last_work else None
    except ValueError:
        return False
    cfg = actor_settings()
    if first is not None and first - day > timedelta(days=cfg.off_era_before_days):
        return True
    return last is not None and day - last > timedelta(days=cfg.off_era_after_days)


def other_evidence(
    written: Collection[str],
    listed: Sequence[str],
    lists: Sequence[tuple[str, Sequence[str]]],
    official: Mapping[str, Sequence[str]],
    titles: Sequence[str],
    same: Callable[[str, str], bool],
) -> CostarReason | None:
    """官方名单没列这个人时「别的证据」(清单 B-26); 没有返回 ``None``. ``written`` 是她在各来源里的写法, ``official`` 是官方名单.

    - 片名直接写了她的完整名字 (名单里更长的名字先从片名里拿掉, 免得撞上别人名字的一部分; 三个字以上才算; 只有名的短假名、
      罗马字等通用名不算, 与清单 B-11「完整名字才算对上」同一口径 ``is_generic_name``);
    - 素人百科列了她, 而官方名单的人全在素人百科名单里 (官方只列了一部分, 清单 R-02). 这一条只说明名单怎么对得上, 不说明她是
      真人女演员: 库里查不到的人能不能凭它补, 由 ``rescue.judge_costar`` 另看."""
    joined = ["".join(title.split()) for title in titles]
    for other in sorted(("".join(name.split()) for name in listed), key=len, reverse=True):
        if other:
            joined = [title.replace(other, "\n") for title in joined]
    for name in written:
        core = "".join(name.split())
        if len(core) >= 3 and not is_generic_name(name) and any(core in title for title in joined):
            return CostarReason.TITLE_NAMED
    credited = [n for names in official.values() for n in names]
    for key, names in lists:
        if key.split(":", 1)[0] != _WIKI_SITE or not any(same(w, n) for w in written for n in names):
            continue
        if credited and all(any(same(c, n) for n in names) for c in credited):
            return CostarReason.WIKI_LISTED
    return None


def contested_seats(
    candidates: Sequence[tuple[Collection[str], Collection[str]]],
    lists: Sequence[Sequence[str]],
    heads: int,
    seats: int,
    same: Callable[[str, str], bool],
) -> set[int]:
    """可能同一座位的单一来源补入 (``candidates``: 各人的写法与站点组), 返回下标.

    两个人来自不同的站点组、没有一份名单把两人都写上, 而补入后名单人数 ``heads`` 多于座位数 ``seats`` (片名人数; 没写时是人数最多
    的那一份来源名单): 是两站给同一个座位写了不同的名字, 算冲突, 两人都不补. 人数装得下时不算."""
    if heads <= seats:
        return set()
    listed = [
        {i for i, (written, _) in enumerate(candidates) if any(same(w, n) for w in written for n in names)}
        for names in lists
    ]
    out: set[int] = set()
    for i, j in combinations(range(len(candidates)), 2):
        if set(candidates[i][1]).isdisjoint(candidates[j][1]) and not any(i in on and j in on for on in listed):
            out |= {i, j}
    return out
