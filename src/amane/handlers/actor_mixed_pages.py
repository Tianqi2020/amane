"""(fork) 资料站把两个人并成一页: 页面主名是库里另一位的名字, 作品表里两人各自的片都有, 别的站却给两人各立一页.

这样的页面主名、别名与资料分不清是谁的. 作品核对只看她的片在不在表里, 拦不住; 两人是不是分开的、各自有哪些片要拿两位的快照比
(``StageNameUpdater``), 所以在处理器里查好再交给 ``aggregate/actor_identity.py::resolve_site_results``.

三条缺一不可. 页面别名里常有几个人共用的短名 (すず、あかり), 主名也可能是她的译名又恰好挂在别人名下: 只看名字会把好页面当成混着两个人的;
作品表里没有另一位独有的片, 就没有依据说混了.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..aggregate.actor_identity import FilmRefs, identity_key, source_group
from ..aggregate.actor_pair_settle import NOT_SAME_MIN_GROUPS
from ..aggregate.actor_second_evidence import fold_all

if TYPE_CHECKING:
    from ..crawlers.actor import ActorMetadata
    from ..db.repository import Repository
    from .actor_stage_name import StageNameUpdater

__all__ = ["MIN_OWN_FILMS", "pages_of_two_people"]

MIN_OWN_FILMS = 2
"""页面作品表里两人各自独有的片至少这么多部: 只有一部可能是漏记的共演."""


async def pages_of_two_people(
    repo: Repository,
    stage_names: StageNameUpdater,
    actor_id: int,
    display_name: str,
    results: Mapping[str, ActorMetadata | None],
    refs: Mapping[str, FilmRefs],
) -> dict[str, str]:
    """混着她和库里另一位 (``FilmRefs.excluded_ids``) 的站 -> 那一位的展示名 (判据见模块说明)."""
    found: dict[str, str] = {}
    own = identity_key(display_name)
    for site, meta in results.items():
        if meta is None or not meta.film_numbers or site not in refs:
            continue
        main = {key for name in (meta.name, meta.current_name) if name and (key := identity_key(name))}
        if own in main:
            continue
        for other_id in refs[site].excluded_ids:
            other = await repo.get_actor(other_id)
            if other is None:
                continue
            if main.isdisjoint(identity_key(n) for n in (other.name, *await repo.get_actor_aliases(other_id))):
                continue
            hers = await stage_names.known_films(actor_id, skip=site, pages=results)
            theirs = await stage_names.known_films(other_id, skip=site)
            films = fold_all(meta.film_numbers)
            if min(len(films & (hers - theirs)), len(films & (theirs - hers))) < MIN_OWN_FILMS:
                continue
            check = await stage_names.pair_check(actor_id, other_id, pages=results)
            apart = {source_group(s) for s in check.second.apart_sites}
            if check.apart_settled is not None and len(apart) >= NOT_SAME_MIN_GROUPS:  # 这一页不能给自己作证
                found[site] = other.name
                break
    return found
