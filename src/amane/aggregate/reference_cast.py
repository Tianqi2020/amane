"""(fork) 名单上只有 JavLibrary 列了、别的站的完整演员表都没有的人转人工审核: 纯函数, 不读数据库.

``rescue.REFERENCE_ONLY_GROUPS`` 的站 (JavLibrary) 演员栏只作参考, 单独列出一个人不能把她补进名单. 前两段只有它给了名单时这一条管不到:
她一开始就在名单里. 这里用同一口径倒过来查名单上的人, 下面几条都满足才算「没有别的依据」:

1. 网上来源 (旧 NFO 不算) 里只有这些站列了她, 用户也没有采纳过她;
2. 至少 ``MIN_COSTAR_GROUPS`` 个独立站点组给了完整演员表 (``costar_gate.COMPLETE_CAST_SITES``), 都没有她 (能不能作数见 ``vouches``);
3. 她自己的演员页 (身份核对已采用的) 作品列表都没有本片 (``ActorEntity.film_pages``).

转审不删演员条目. 要在找补入候选之前查: 她离开名单后, 完整演员表里另一个被当成她改名的人 (``ExtraCostar.renamed_from``) 才会按现行规则补入.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import ActorGender
from .actor_merge import NON_INDEPENDENT_SITES, costar_matcher, site_group
from .cast_count import count_matches
from .costar_gate import COMPLETE_CAST_SITES
from .rescue import MIN_COSTAR_GROUPS, NOT_ENOUGH_ALONE_GROUPS, REFERENCE_ONLY_GROUPS

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from ..crawlers.models import FilmActor
    from .actor_merge import ActorEntity

__all__ = ["unbacked_reference_names"]


def _non_male(actors: Sequence[FilmActor]) -> list[str]:
    return [item.name for item in actors if item.name and item.gender != ActorGender.MALE]


def unbacked_reference_names(
    current: Sequence[FilmActor],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity],
    *,
    approved: Collection[str] = (),
    stated: int | None = None,
) -> list[str]:
    """``current`` 里要转人工审核的人 (名单上的写法, 按名单顺序). ``stated`` 是片名写的出演人数 (没写为 ``None``)."""
    usable = [(key, actors) for key, actors in sources if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    matcher = costar_matcher(identity, [current, *(actors for _, actors in usable)])

    def listed(name: str, actors: Sequence[FilmActor]) -> bool:
        return any(matcher.same(name, item.name) for item in actors if item.name)

    def groups(name: str) -> set[str]:
        return {site_group(key) for key, actors in usable if listed(name, actors)}

    def on_file(name: str) -> bool:
        """演员库里有这个人, 不是占位."""
        return any(
            (e := identity.get(piece)) is not None and bool(e.ids) and not e.placeholder
            for piece in matcher.pieces(name)
        )

    listed_now = _non_male(current)
    # (Q408) 参考站与佐证站彼此不算数, 与 ``rescue.judge_costar`` 同一口径; 只有佐证站的人进不了主名单, 这里要求带参考站
    weak = [name for name in listed_now if (g := groups(name)) <= NOT_ENOUGH_ALONE_GROUPS and g & REFERENCE_ONLY_GROUPS]
    fits = stated is not None and count_matches(stated, non_male=len(listed_now), total=len(current))

    def vouches(actors: Sequence[FilmActor]) -> bool:
        """这份完整演员表能不能说明表里没有的人没出演: 与名单有交集; 多出来又定不下是谁的人 (不会按现行规则补入: 只有一个站点组列了, 演员库里
        也没有) 都能配给名单上别的没对上的人, 否则多出来的可能就是她的另一个名字; 名单现在的人数与片名一致时, 这份表的人数也要一致."""
        names = _non_male(actors)
        if not any(listed(name, current) for name in names):
            return False
        if fits and not count_matches(stated, non_male=len(names), total=len(actors)):
            return False
        unknown = [
            name
            for name in names
            if not listed(name, current) and len(groups(name)) < MIN_COSTAR_GROUPS and not on_file(name)
        ]
        spare = [name for name in listed_now if name not in weak and not listed(name, actors)]
        return len(unknown) <= len(spare)

    complete = [
        (site_group(key), actors)
        for key, actors in usable
        if key.split(":", 1)[0] in COMPLETE_CAST_SITES and vouches(actors)
    ]
    return [
        name
        for name in weak
        if len({group for group, actors in complete if not listed(name, actors)}) >= MIN_COSTAR_GROUPS
        and not any(matcher.same(name, other) for other in approved)
        and not any((e := identity.get(piece)) is not None and e.film_pages for piece in matcher.pieces(name))
    ]
