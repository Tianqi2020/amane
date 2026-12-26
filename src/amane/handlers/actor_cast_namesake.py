"""(fork) 她的单人片里, 别的来源写成库里另一位、两人名字又极像: 可能是同一个人 (同一个名字的两种写法建成了两条).

只读库里已存的影片来源快照 (``Metadata.raw[站].actors``, 旧 NFO、过期与身份未放行的不算). 一部片里某站只列一个人、这个名字只属于库里另一位演员
(展示名, 或不是通用名的别名) 且不是她的任何名字, 记一票; 同一部片有两个以上独立来源组 (``actor_merge.site_group``) 投给同一位、两人展示名极像, 才提. 两个方向都算 (``pair_votes``), 提待审
(``ActorScrapeHandler._propose_cast_namesakes``)、重审 (``reviews/rejudge/facet_dedup.py``) 与规则重跑的选人 (``handlers/rule_targets.py``) 共用这一份.

有票的一对, 同一部单人片有三个以上独立来源组指向同一位、又没有反证时直接合并 (``namesake_merge``), 其余记待审.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import birthday_conflict, normalize_id, profile_evidence
from ..aggregate.actor_identity import FILL_ONLY, SiteStatus, identity_key
from ..aggregate.actor_merge import site_group
from ..aggregate.name_strength import is_generic_name
from ..aggregate.stale import current_sources
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..db.actor_person import locked_fields_of
from ..db.models import FacetKind
from ..enums import ActorField, SiteName
from ..utils.name_key import match_key
from ..utils.name_variants import has_kana, kana_key
from .actor_stage_name import StageNameUpdater, body_of

if TYPE_CHECKING:
    from ..db.models import Actor
    from ..db.repository import Repository

__all__ = [
    "NamesakeVote",
    "alike_names",
    "describe_votes",
    "lookalike_ids",
    "merge_basis",
    "namesake_merge",
    "namesake_votes",
    "pair_votes",
    "votes_between",
]

_MIN_ALIKE_LEN = 3
_MIN_GROUPS = 2
_MIN_MERGE_GROUPS = 3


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


async def _accepted_pages(repo: Repository, actor: Actor) -> dict[str, ActorMetadata]:
    """采信着的资料页 (只凭生日认回来的 ``FILL_ONLY`` 页与旧 NFO 不算)."""
    assert actor.id is not None
    pages: dict[str, ActorMetadata] = {}
    for record in await repo.list_actor_identity_records(actor.id):
        if record.status != SiteStatus.ACCEPTED or record.detail.get(FILL_ONLY) or record.site == SiteName.LOCAL_NFO:
            continue
        with suppress(ValueError):  # 没有快照或旧快照解析不出就当没有
            pages[record.site] = ActorMetadata.model_validate((actor.raw or {}).get(record.site))
    return pages


def _one_number_off(a: ActorMetadata, b: ActorMetadata) -> bool:
    """两页身高、腰、臀、罩杯四项都有值且全相同, 只有胸围不同: 同一组数里写错了一项."""
    same = ((a.height, b.height), (a.waist, b.waist), (a.hip, b.hip), ((a.cup or "").upper(), (b.cup or "").upper()))
    return all(x and x == y for x, y in same) and bool(a.bust and b.bust and a.bust != b.bust)


async def _body_apart(repo: Repository, a: Actor, b: Actor, theirs: Mapping[str, ActorMetadata]) -> bool:
    """身材差别很大. 差的只是胸围、而同一个站的两页也只差胸围 (``_one_number_off``) 时不算."""
    _, far = profile_evidence(None, body_of(a), None, body_of(b))
    if not far:
        return False
    if any(not item.startswith("胸围") for item in far):
        return True
    mine = await _accepted_pages(repo, a)
    return not any(_one_number_off(mine[site], theirs[site]) for site in mine.keys() & theirs.keys())


async def _dmm_apart(repo: Repository, a: Actor, b: Actor) -> bool:
    """两人都有 DMM 署名给的女优编号且不同 (口径同 ``actor_dup``: 只认 DMM 自己的编号)."""
    assert a.id is not None and b.id is not None
    first, second = [
        {v for raw in (await repo.get_actor_site_ids(i)).get("dmm", ()) if (v := normalize_id("dmm", raw))}
        for i in (a.id, b.id)
    ]
    return bool(first and second and first != second)


async def _against(
    repo: Repository, updater: StageNameUpdater, lone: Actor, other: Actor, theirs: Mapping[str, ActorMetadata]
) -> bool:
    """有反证或不该自动合并的情形."""
    assert lone.id is not None and other.id is not None
    names = [lone.name, other.name]
    if (
        not updater.auto_merge
        or any(is_generic_name(n) for n in names)
        or await updater.weak_names(lone.name, other.name)
        # 用户锁了别名、或手工定过要被并掉的那个名字的, 交人工
        or any(ActorField.ALIASES in locked_fields_of(a) for a in (lone, other))
        or await repo.facet_name_pinned(FacetKind.ACTOR, lone.name)
        or updater.is_declined(names, await repo.list_facet_dedup_declined(FacetKind.ACTOR))
        or await updater.has_no_films(names)
        or birthday_conflict(lone.birthday, other.birthday)
        or await _dmm_apart(repo, lone, other)
        or await _body_apart(repo, lone, other, theirs)
    ):
        return True
    mine, others = [{fold_number(n) for n in await repo.get_actor_film_numbers(i)} for i in (lone.id, other.id)]
    # ``settled`` 说的「各站各有两人各自的页面」不算反证: 写错的名字在站上本来就会另立一页
    return bool(mine & others) or bool((await updater.pair_check(lone.id, other.id)).hard)


async def merge_basis(repo: Repository, updater: StageNameUpdater, lone: Actor, other: Actor) -> str | None:
    """``lone`` 的单人片别的来源写成 ``other``, 够不够直接把 ``lone`` 并进 ``other``: 够时返回依据, 否则 ``None``.

    同一部单人片有三个以上独立来源组指向 ``other`` (单人署名写成这一位的站, 加上这一位采信着、作品表列着这部片的资料页),
    ``lone`` 的单人片只指向这一位, 且没有反证 (``_against``)."""
    votes = await namesake_votes(repo, lone)
    if list(votes) != [other.name]:
        return None
    theirs = await _accepted_pages(repo, other)
    for film in votes[other.name]:
        number = fold_number(film.number)
        listing = sorted(
            site for site, page in theirs.items() if number in {fold_number(n) for n in page.film_numbers if n}
        )
        groups = {site_group(site) for site in (*film.written, *listing)}
        if len(groups) >= _MIN_MERGE_GROUPS:
            break
    else:
        return None
    if await _against(repo, updater, lone, other, theirs):
        return None
    pages = f", {'、'.join(listing)} 的页面作品表列着这部片" if listing else ""
    return f"{describe_votes([film])}{pages}; {len(groups)} 个独立来源组指向「{other.name}」, 没有反证"


async def namesake_merge(
    repo: Repository, updater: StageNameUpdater, first: Actor, second: Actor
) -> tuple[Actor, Actor, str] | None:
    """两个方向各按 ``merge_basis`` 判一次: ``(并掉的那位, 留下名字的那位, 依据)``. 两个方向都成立时说不准该留哪个名字, 不合."""
    found = [
        (lone, other, basis)
        for lone, other in ((first, second), (second, first))
        if (basis := await merge_basis(repo, updater, lone, other)) is not None
    ]
    return found[0] if len(found) == 1 else None


def describe_votes(films: Sequence[NamesakeVote]) -> str:
    """番号与各站写的名字 (最多三部)."""
    return "; ".join(
        f"{film.number}: " + "、".join(f"{site} 写「{name}」" for site, name in sorted(film.written.items()))
        for film in films[:3]
    )
