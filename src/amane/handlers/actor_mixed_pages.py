"""(fork) 资料站把两个人并成一页: 页面主名是库里另一位的名字, 别的站却给两人各立一页.

这样的页面作品表里两人的片都有, 主名、别名与资料分不清是谁的. 作品核对只看她的片在不在表里, 拦不住; 两人是不是分开的要拿两位的快照比
(``StageNameUpdater.pair_check``), 所以在处理器里查好再交给 ``aggregate/actor_identity.py::resolve_site_results``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..aggregate.actor_identity import FilmRefs, identity_key, source_group
from ..aggregate.actor_pair_settle import NOT_SAME_MIN_GROUPS

if TYPE_CHECKING:
    from ..crawlers.actor import ActorMetadata
    from ..db.repository import Repository
    from .actor_stage_name import StageNameUpdater

__all__ = ["pages_of_two_people"]


async def pages_of_two_people(
    repo: Repository,
    stage_names: StageNameUpdater,
    actor_id: int,
    display_name: str,
    results: Mapping[str, ActorMetadata | None],
    refs: Mapping[str, FilmRefs],
) -> dict[str, str]:
    """主名属于库里另一位 (``FilmRefs.excluded_ids``)、且两人在至少 ``NOT_SAME_MIN_GROUPS`` 个独立站点组各有一页的站 -> 那一位的展示名."""
    apart: dict[int, str | None] = {}
    found: dict[str, str] = {}
    own = identity_key(display_name)
    for site, meta in results.items():
        if meta is None or not meta.name or identity_key(meta.name) == own or site not in refs:
            continue
        for other_id in refs[site].excluded_ids:
            if other_id not in apart:
                apart[other_id] = await _separate_person(repo, stage_names, actor_id, other_id, results)
            if (name := apart[other_id]) is not None:
                found[site] = name
                break
    return found


async def _separate_person(
    repo: Repository,
    stage_names: StageNameUpdater,
    actor_id: int,
    other_id: int,
    results: Mapping[str, ActorMetadata | None],
) -> str | None:
    check = await stage_names.pair_check(actor_id, other_id, pages=results)
    if check.settled is None or len({source_group(s) for s in check.second.apart_sites}) < NOT_SAME_MIN_GROUPS:
        return None
    other = await repo.get_actor(other_id)
    return other.name if other is not None else None
