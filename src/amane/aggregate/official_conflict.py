"""(fork, 用户 12-21) 资料站页面作品与官方出演者名单的冲突核对 (纯函数, 无 I/O).

页面 P 是不是这位演员 X 的, 不按「零重合的影片有几部」判 (热门演员影片多, 光按部数会堆出大批人工待审), 改看页面作品表里**库里有完整官方出演者名单**的影片:

- 可核对片: 官方名单 (片商官网 / DMM 等官方来源) **完整** —— 名单的非男人数与片名写的人数对上 (``cast_count.official_list_is_complete``), 或标着单体作品
  且官方只列 1 人. 官方没列全不算反证 (多人片官网常只列主演, 用户 12-19), 判不了完整的不算可核对.
- 冲突片: 可核对片里官方名单没有 X (主名、别名、页面上的名字都算同一人), 列的却是库里另一位演员 A, 且 A 与 X 不是同一人 (A 的名字与 X 的名字互不重合,
  也不在「可能同一人」待审里).

冲突片数 / 可核对片数 > 25% 且冲突不少于 2 部才判页面不是同一人 (``actor_identity.assess_film_overlap``).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field

from ..enums import ActorGender
from .actor_identity import identity_key
from .cast_count import stated_cast_size

__all__ = ["FilmVerdict", "credit_keys", "credit_parts", "is_complete_official_list", "judge_film"]

_SPLIT = re.compile(r"[（）()、,，/／・]")
SOLO_TAGS = frozenset({"単体作品", "单体作品", "単体"})
"""影片标着它就是单体作品: 官方名单只列 1 人时, 名单就是完整的."""


@dataclass(frozen=True)
class FilmVerdict:
    checkable: bool = False
    """官方名单完整, 这部片可核对."""
    agrees: bool = False
    """官方名单里有这位演员 (主名、别名、页面上的名字)."""
    others: tuple[str, ...] = field(default_factory=tuple)
    """官方名单里没认出是这位演员的署名 (待在库里找她们是谁)."""


def credit_parts(name: str) -> list[str]:
    """官方署名拆开的写法 (整个署名, 加括号 / 顿号 / 斜线拆出的各段)."""
    return list(dict.fromkeys([name.strip(), *(p.strip() for p in _SPLIT.split(name) if p.strip())]))


def credit_keys(name: str) -> set[str]:
    return {key for part in credit_parts(name) if (key := identity_key(part))}


def is_complete_official_list(
    titles: Iterable[str], official: Sequence[tuple[str, ActorGender]], tags: Collection[str] = ()
) -> bool:
    """官方名单是完整的: 片名写了人数 N 且名单非男人数等于 N, 或标着单体作品且名单只有 1 人."""
    listed = [name for name, _ in official if name]
    non_male = sum(1 for name, gender in official if name and gender != ActorGender.MALE)
    stated = stated_cast_size(titles)
    if stated is not None:
        return non_male == stated
    return len(listed) == 1 and bool(SOLO_TAGS & set(tags))


def judge_film(
    titles: Iterable[str],
    official: Sequence[tuple[str, ActorGender]],
    tags: Collection[str],
    own_keys: Collection[str],
) -> FilmVerdict:
    """一部库里的影片对照 X: ``own_keys`` 是 X 的主名 / 别名 / 页面上的名字的身份比对键."""
    if not official or not is_complete_official_list(titles, official, tags):
        return FilmVerdict()
    own = set(own_keys)
    others: list[str] = []
    for name, gender in official:
        if not name or gender == ActorGender.MALE:
            continue
        if credit_keys(name) & own:
            return FilmVerdict(checkable=True, agrees=True)
        others.append(name)
    return FilmVerdict(checkable=True, others=tuple(others))
