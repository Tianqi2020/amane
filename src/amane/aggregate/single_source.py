"""(fork) 只有一个来源给出的人 (清单 B-23, 用户 12-27): 本片有没有官方名单、有没有认错人 / 曾用名的疑点. 纯函数, 不读库.

用户原话: 「如果信息源只有一个，那就采信（没有冲突的前提下）」; 「有名单的可以按照B-26来，没有名单的就要去看javdb的演员作品列表里面有没有
这部作品，是不是演员认错了，或者是曾用名，多角度进行判定。」判定本身在 ``rescue.judge_costar``: 作品表里有本片 (身份核对 ``CONFIRMED``) 压过这里的
疑点; 作品表里没有本片不单独算冲突.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from .actor_merge import ActorEntity, is_role_name
from .cast_counter import may_be_same_name
from .cast_ruling import writing_key
from .given_name import given_only
from .rescue import CostarReason

__all__ = ["official_names_by_source", "single_source_doubt"]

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
