"""(fork) 她的单人片里, 别的来源写成库里另一位、两人名字又极像: 可能是同一个人 (同一个名字的两种写法建成了两条).

只读库里已存的影片来源快照 (``Metadata.raw[站].actors``, 旧 NFO、过期与身份未放行的不算). 一部片里某站只列一个人、这个名字只属于库里另一位演员
(展示名, 或不是通用名的别名) 且不是她的任何名字, 记一票; 同一部片有两个以上独立来源组 (``actor_merge.site_group``) 投给同一位、两人展示名极像, 才提. 两个方向都算 (``pair_votes``), 提待审
(``ActorScrapeHandler._propose_cast_namesakes``)、重审 (``reviews/rejudge/facet_dedup.py``) 与规则重跑的选人 (``handlers/rule_targets.py``) 共用这一份.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..aggregate.actor_identity import identity_key
from ..aggregate.actor_merge import site_group
from ..aggregate.name_strength import is_generic_name
from ..aggregate.stale import current_sources
from ..enums import SiteName
from ..utils.name_key import match_key
from ..utils.name_variants import has_kana, kana_key

if TYPE_CHECKING:
    from ..db.models import Actor
    from ..db.repository import Repository

__all__ = [
    "NamesakeVote",
    "alike_names",
    "describe_votes",
    "lookalike_ids",
    "namesake_votes",
    "pair_votes",
    "votes_between",
]

_MIN_ALIKE_LEN = 3
_MIN_GROUPS = 2


@dataclass(frozen=True)
class NamesakeVote:
    number: str
    written: Mapping[str, str]
    """站 -> 它写的名字."""


def alike_names(a: str, b: str) -> bool:
    """两个名字极像: 比对键等长 (至少 ``_MIN_ALIKE_LEN``) 只差一个字, 或假名读音相同."""
    ka, kb = match_key(a), match_key(b)
    if len(ka) == len(kb) >= _MIN_ALIKE_LEN and sum(x != y for x, y in zip(ka, kb, strict=True)) == 1:
        return True
    return has_kana(a) and has_kana(b) and kana_key(a) == kana_key(b)


def lookalike_ids(names: Iterable[tuple[int, str]]) -> dict[int, set[int]]:
    """``(演员 id, 展示名)`` 里名字极像 (``alike_names``) 的: id -> 像它的那些 id. 按「去掉一个字的比对键」与假名读音分桶, 不两两比."""
    known = dict(names)
    buckets: dict[tuple[object, str], list[int]] = {}
    for actor_id, name in known.items():
        key = match_key(name)
        if len(key) >= _MIN_ALIKE_LEN:
            for i in range(len(key)):
                buckets.setdefault((i, key[:i] + key[i + 1 :]), []).append(actor_id)
        if has_kana(name):
            buckets.setdefault(("kana", kana_key(name)), []).append(actor_id)
    out: dict[int, set[int]] = {}
    for found in buckets.values():
        for a in found:
            for b in found:
                if a != b and alike_names(known[a], known[b]):
                    out.setdefault(a, set()).add(b)
    return out


def _lone_names(raw: Mapping[str, object] | None) -> dict[str, str]:
    """站 -> 它这部片唯一列出的名字; 列了几个人的不看. 同一站不同语言的快照各看各的."""
    out: dict[str, str] = {}
    for source, snapshot in sorted(current_sources(raw).items()):
        site = source.split(":", 1)[0]
        entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if site == SiteName.LOCAL_NFO.value or not isinstance(entries, list):
            continue
        names = {
            key: str(entry["name"])
            for entry in entries
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
            if (key := identity_key(entry["name"]))
        }
        if len(names) == 1:
            out.setdefault(site, next(iter(names.values())))
    return out


async def _owner(repo: Repository, name: str) -> Actor | None:
    """这个名字只属于库里一位演员 (展示名, 或不是通用名的别名) 时返回这一位."""
    found = await repo.find_actors_like_name(name)
    if len(found) != 1:
        return None
    [actor] = found
    if identity_key(actor.name) != identity_key(name) and is_generic_name(name):
        return None
    return actor


async def namesake_votes(repo: Repository, actor: Actor) -> dict[str, list[NamesakeVote]]:
    """名字极像的另一位的展示名 -> 投给那一位的单人片 (只含两个以上独立来源组的片)."""
    assert actor.id is not None
    films = await repo.get_actor_only_film_raws(actor.id)
    if not films:
        return {}
    hers = {identity_key(n) for n in (actor.name, *await repo.get_actor_aliases(actor.id))}
    owners: dict[str, Actor | None] = {}
    out: dict[str, list[NamesakeVote]] = {}
    for number, raw in films:
        ballots: dict[int, dict[str, str]] = {}
        for site, name in _lone_names(raw).items():
            if identity_key(name) in hers:
                continue
            if name not in owners:
                owners[name] = await _owner(repo, name)
            other = owners[name]
            if other is None or other.id is None or other.id == actor.id or not alike_names(actor.name, other.name):
                continue
            ballots.setdefault(other.id, {})[site] = name
        for written in ballots.values():
            if len({site_group(site) for site in written}) >= _MIN_GROUPS:
                other = owners[next(iter(written.values()))]
                assert other is not None
                out.setdefault(other.name, []).append(NamesakeVote(number, written))
    return out


async def pair_votes(repo: Repository, first: Actor, second: Actor) -> list[NamesakeVote]:
    """两个人之间的票, 两个方向都算 (甲的单人片署成乙, 或乙的署成甲); 展示名不像的不看影片."""
    if first.id == second.id or not alike_names(first.name, second.name):
        return []
    return [
        *(await namesake_votes(repo, first)).get(second.name, []),
        *(await namesake_votes(repo, second)).get(first.name, []),
    ]


async def votes_between(repo: Repository, names: Sequence[str]) -> list[NamesakeVote]:
    """按两个展示名查 ``pair_votes``; 不是库里的两位演员时为空."""
    actors = await repo.get_actors_by_names(list(names))
    return await pair_votes(repo, actors[0], actors[1]) if len(actors) == 2 else []


def describe_votes(films: Sequence[NamesakeVote]) -> str:
    """番号与各站写的名字 (最多三部)."""
    return "; ".join(
        f"{film.number}: " + "、".join(f"{site} 写「{name}」" for site, name in sorted(film.written.items()))
        for film in films[:3]
    )
