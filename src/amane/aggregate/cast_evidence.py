"""(fork) 每个人的来源 (Q336): 聚合结束时按全部可用快照逐个比写法与来源人物编号, 列出「哪些站列了她」, 不改任何取值.

- 同一人判断: 引擎的共演比对 (``costar_matcher``: 繁简、括号别名、演员库实体) 加假名写法 (``writing_key``); 同一站点组里人物编号相同的
  也算她 (写法对不上时靠它).
- 快照: 取值用的那份 (``state.usable``, 不含被排除 / held 的) 加上通过核对、允许补演员的兜底结果; 旧 NFO 不算来源.
- 名单外、但有来源列了的人 (被筛掉 / 待审 / 判男优...) 也给一项 (``in_cast=False``), 删人时解释器要知道「还有谁列她」. 只在被排除 / held 的
  快照里出现的人, 列那些快照 (解释器据此认出「列她的来源被判成另一部片」); 名单内的人只列可用的来源.
- 资料页 (``PageListing``): 收尾裁定读到的 ``state.cast_pages`` (身份核对已采用的页); 没读的留空, 不另发请求.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from ..enums import MetadataField
from ..lineage.cast_changes import CastEvidence, PageListing, SiteListing
from ..utils.name_key import match_key
from .actor_merge import NON_INDEPENDENT_SITES, costar_matcher, costar_pieces, site_group
from .cast_ruling import writing_key

if TYPE_CHECKING:
    from ..crawlers.models import FilmActor, MediaMetadata
    from .engine import ExecutionState

_Item = tuple[str, "FilmActor"]


def _items(snapshots: Mapping[str, MediaMetadata]) -> list[_Item]:
    return [
        (key, actor)
        for key, data in snapshots.items()
        if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
        for actor in data.actors
        if actor.name
    ]


def build_cast_evidence(state: ExecutionState) -> dict[str, CastEvidence]:
    """名字 → 这个人的来源. 键: 名单上的人用名单写法; 名单外的人用第一个列了她的来源里的写法 (同一人只一项).
    纯函数, 不发请求、不读库; 沙盒 (离线重算) 里同样可用."""
    usable = {key: data for key, data in state.usable.items() if data is not None}
    for cand in state.rescue_candidates:
        if MetadataField.ACTORS in cand.wanted and cand.key not in state.excluded and cand.key not in state.held:
            usable.setdefault(cand.key, cand.data)
    barred = {
        key: data
        for key, data in state.fetched.items()
        if data is not None and (key in state.excluded or key in state.held)
    }
    items, barred_items = _items(usable), _items(barred)
    items += [(key, a) for key, actors in state.borrowed_cast for a in actors]  # (fork, Q338 / Q340) 借来的写明出处
    cast = [actor.name for actor in state.result.actors]
    matcher = costar_matcher(
        state.actor_identity,
        [list(state.result.actors), *(data.actors for data in (*usable.values(), *barred.values()))],
    )

    def same(a: str, b: str) -> bool:
        if matcher.same(a, b):
            return True
        return bool({writing_key(p) for p in matcher.pieces(a)} & {writing_key(p) for p in matcher.pieces(b)})

    def actor_id(name: str) -> int | None:
        entity = state.actor_identity.get(name)
        if entity is None or entity.ambiguous or len(entity.ids) != 1:
            return None
        return next(iter(entity.ids))

    def matching(name: str, pool: Sequence[_Item]) -> list[_Item]:
        found = [(key, a) for key, a in pool if same(name, a.name)]
        ids = {(site_group(key), a.source_person_id) for key, a in found if a.source_person_id}
        found.extend(
            (key, a) for key, a in pool if (site_group(key), a.source_person_id) in ids and (key, a) not in found
        )
        return found

    def pages(name: str) -> tuple[PageListing, ...]:
        out: dict[tuple[str, int | None], PageListing] = {}
        for person in state.cast_pages:
            if person.mentioned_by or not any(same(name, n) for n in (person.name, *person.names)):
                continue
            owner = actor_id(person.name)
            for site in person.sites:
                out.setdefault((site, owner), PageListing(site=site, actor_id=owner, verdict="accepted"))
        return tuple(out.values())

    fetched_at = {o.key: o.fetched_at.isoformat() for o in state.observations}
    snapshots = {**barred, **usable}

    def listings(found: Iterable[_Item]) -> tuple[SiteListing, ...]:
        first: dict[str, SiteListing] = {}
        for key, item in found:
            first.setdefault(
                key,
                SiteListing(
                    site=key,
                    group=site_group(key),
                    written=item.name,
                    person_id=item.source_person_id,
                    url=getattr(snapshots.get(key), "source_url", None),
                    fetched_at=fetched_at.get(key),
                ),
            )
        return tuple(first.values())

    out: dict[str, CastEvidence] = {}
    claimed: set[int] = set()

    def record(name: str, found: Sequence[_Item], *, in_cast: bool) -> None:
        claimed.update(id(item) for _, item in found)
        out.setdefault(
            name,
            CastEvidence(
                person=name, actor_id=actor_id(name), in_cast=in_cast, listings=listings(found), pages=pages(name)
            ),
        )

    for name in cast:
        record(name, matching(name, items), in_cast=True)
        claimed.update(id(item) for _, item in matching(name, barred_items))
    for pool in (items, barred_items):
        for _, item in pool:
            if id(item) not in claimed:
                record(item.name, matching(item.name, pool), in_cast=False)
                if pool is items:
                    claimed.update(id(other) for _, other in matching(item.name, barred_items))
    for person in state.cast_pages:
        if not person.mentioned_by and not any(same(person.name, known) for known in out):
            record(person.name, (), in_cast=False)
    return out


def lookup(
    evidence: Mapping[str, CastEvidence],
    name: str,
    *,
    actor_id: int | None = None,
    same_person: Callable[[str, str], bool] | None = None,
) -> CastEvidence | None:
    """按写法 (名单写法, 再来源写法), 再按演员 id、``same_person`` 找一个人的来源. 删人时用改前名单的写法来找, 名单里的写法可能已改成展示名.
    ``same_person`` 缺省按 ``match_key`` 相同."""
    if found := evidence.get(name):
        return found
    keys = {match_key(piece) for piece in costar_pieces(name)} - {""}
    for entry in evidence.values():
        if match_key(entry.person) in keys:
            return entry
    for entry in evidence.values():
        if any(match_key(item.written) in keys for item in entry.listings):
            return entry
    if actor_id is not None:
        for entry in evidence.values():
            if entry.actor_id == actor_id:
                return entry
    if same_person is not None:
        for entry in evidence.values():
            if same_person(name, entry.person):
                return entry
    return None


__all__ = ["build_cast_evidence", "lookup"]
