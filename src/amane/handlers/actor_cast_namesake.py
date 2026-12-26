"""(fork) 她的单人片里, 别的来源写成库里另一位、两人名字又极像: 可能是同一个人 (同一个名字的两种写法建成了两条).

只读库里已存的影片来源快照 (``Metadata.raw[站].actors``, 旧 NFO、过期与身份未放行的不算). 一部片里某站只列一个人、这个名字只属于库里另一位演员
(展示名, 或不是通用名的别名) 且不是她的任何名字, 记一票; 同一部片有两个以上独立来源组 (``actor_merge.site_group``) 投给同一位、两人展示名极像, 才提. 两个方向都算 (``pair_votes``), 提待审
(``ActorScrapeHandler._propose_cast_namesakes``)、重审 (``reviews/rejudge/facet_dedup.py``) 与规则重跑的选人 (``handlers/rule_targets.py``) 共用这一份.

有票的一对, 同一部单人片有三个以上独立来源组指向同一位、多过署本人名字的组、又没有反证时直接合并 (``namesake_merge``), 其余记待审.
多人片里名字写错一个字建出来的另一条演员另按 ``miscredit_merge`` 合并 (提审、重审、规则重跑的选人同样共用).
合并用的独立来源组 (``_group``) 在同源站之外, 互相照抄的站也只算一组. 她的单人片有任何一处署成第三个人、各站给两人分立两页达三组、
这一对的自动合并撤销过的, 都不合.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import birthday_conflict, profile_evidence
from ..aggregate.actor_identity import (
    FILL_ONLY,
    INDEPENDENCE_GROUPS,
    SiteStatus,
    identity_key,
    source_group,
)
from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES, site_group
from ..aggregate.name_keyed_pages import NAME_KEYED_SITES
from ..aggregate.name_strength import is_generic_name
from ..aggregate.stale import current_sources
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..db.actor_person import locked_fields_of
from ..db.models import FacetKind
from ..enums import ActorField, SiteName
from ..utils.name_key import match_key
from ..utils.name_variants import has_kana, kana_key
from .actor_borrowed_name import MIN_ALIKE_LEN, alike_names, cast_keys, dmm_apart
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
    "miscredit_basis",
    "miscredit_merge",
    "namesake_merge",
    "namesake_votes",
    "pair_votes",
    "votes_between",
]

_MIN_GROUPS = 2
_MIN_MERGE_GROUPS = 3
_SPLIT_GROUPS = 3
_CO_LISTED_LIMIT = 2


@dataclass(frozen=True)
class NamesakeVote:
    number: str
    written: Mapping[str, str]
    """站 -> 它写的名字."""
    own: frozenset[str] = field(default=frozenset())
    """这部片单人署名写她本人名字 (含别名) 的站."""


def lookalike_ids(names: Iterable[tuple[int, str]]) -> dict[int, set[int]]:
    """``(演员 id, 展示名)`` 里名字极像 (``alike_names``) 的: id -> 像它的那些 id. 按「去掉一个字的比对键」与假名读音分桶, 不两两比."""
    known = dict(names)
    buckets: dict[tuple[object, str], list[int]] = {}
    for actor_id, name in known.items():
        key = match_key(name)
        if len(key) >= MIN_ALIKE_LEN:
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


def _lone_entries(raw: Mapping[str, object] | None) -> Iterator[tuple[str, str]]:
    """``(站, 它这部片唯一列出的名字)``; 列了几个人的不看. 同一站不同语言的快照各看各的."""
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
            yield site, next(iter(names.values()))


def _lone_names(raw: Mapping[str, object] | None) -> dict[str, str]:
    """站 -> 它唯一列出的名字; 一个站几份快照时取第一份."""
    out: dict[str, str] = {}
    for site, name in _lone_entries(raw):
        out.setdefault(site, name)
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
                own = frozenset(site for site, name in _lone_entries(raw) if identity_key(name) in hers)
                out.setdefault(other.name, []).append(NamesakeVote(number, written, own))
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


def _group(site: str) -> str:
    """自动合并数来源用的独立来源组: 同源站 (``site_group``) 与互相照抄的站 (``INDEPENDENCE_GROUPS``) 都只算一组."""
    base = site.split(":", 1)[0]
    if base in INDEPENDENCE_GROUPS or base in INDEPENDENCE_GROUPS.values():
        return source_group(base)
    return site_group(base)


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


async def _credited_elsewhere(repo: Repository, lone: Actor, other: Actor) -> bool:
    """``lone`` 的任一部单人片里, 有来源单人署名指向库里这两位以外的演员 (名字像不像、几个来源都算)."""
    assert lone.id is not None and other.id is not None
    hers = {identity_key(n) for n in (lone.name, *await repo.get_actor_aliases(lone.id))}
    names = {
        name
        for _, raw in await repo.get_actor_only_film_raws(lone.id)
        for _, name in _lone_entries(raw)
        if identity_key(name) not in hers
    }
    for name in sorted(names):
        if any(a.id not in (lone.id, other.id) for a in await repo.find_actors_like_name(name)):
            return True
    return False


async def _against(
    repo: Repository,
    updater: StageNameUpdater,
    lone: Actor,
    other: Actor,
    theirs: Mapping[str, ActorMetadata],
    *,
    co_listed_ok: bool = False,
) -> bool:
    """有反证或不该自动合并的情形. ``co_listed_ok``: 两人同在一部片由调用方按来源组数另判 (``miscredit_basis``)."""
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
        or await repo.facet_merge_undone(FacetKind.ACTOR, names)
        or await _credited_elsewhere(repo, lone, other)
        or await updater.has_no_films(names)
        or birthday_conflict(lone.birthday, other.birthday)
        or await dmm_apart(repo, lone, other)
        or await _body_apart(repo, lone, other, theirs)
    ):
        return True
    mine, others = [{fold_number(n) for n in await repo.get_actor_film_numbers(i)} for i in (lone.id, other.id)]
    if mine & others and not co_listed_ok:
        return True
    check = await updater.pair_check(lone.id, other.id)
    hard = [h for h in check.hard if not (co_listed_ok and h == check.listed_apart)]
    # 写错的名字在站上本来就会另立一页, 不到 ``_SPLIT_GROUPS`` 组分立时不算反证 (``settled`` 的推断也不看)
    return bool(hard) or len({_group(site) for site in check.second.apart_sites}) >= _SPLIT_GROUPS


async def merge_basis(repo: Repository, updater: StageNameUpdater, lone: Actor, other: Actor) -> str | None:
    """``lone`` 的单人片别的来源写成 ``other``, 够不够直接把 ``lone`` 并进 ``other``: 够时返回依据, 否则 ``None``.

    同一部单人片有三个以上独立来源组 (``_group``) 指向 ``other`` (单人署名写成这一位的站, 加上这一位采信着、作品表列着这部片的
    资料页), 且多过单人署名写 ``lone`` 本人名字的组; ``lone`` 的单人片没有一处署成第三个人, 且没有反证 (``_against``)."""
    if not (films := (await namesake_votes(repo, lone)).get(other.name)):
        return None
    theirs = await _accepted_pages(repo, other)
    for film in films:
        number = fold_number(film.number)
        listing = sorted(
            site for site, page in theirs.items() if number in {fold_number(n) for n in page.film_numbers if n}
        )
        groups = {_group(site) for site in (*film.written, *listing)}
        if len(groups) >= _MIN_MERGE_GROUPS and len(groups) > len({_group(site) for site in film.own}):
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


_MAX_WRONG_FILMS = 3
_FULL_MATCH_GROUPS = 2
_BODY_FIELDS = ("birthday", "height", "bust", "waist", "hip", "cup")


async def _has_own_identity(repo: Repository, actor: Actor) -> bool:
    """有生日、身材、DMM 编号或资料站的人物编号 (avbase 自动建的人物页除外)."""
    assert actor.id is not None
    if any(getattr(actor, name) for name in _BODY_FIELDS) or set(actor.provider_ids or {}) - {SiteName.AVBASE.value}:
        return True
    ids = await repo.get_actor_site_ids(actor.id)
    return bool(ids.get("dmm") or ids.get("r18dev"))


def _same_but_one(wrong: list[str], right: list[str], wrong_keys: set[str], right_keys: set[str]) -> bool:
    """两份多人名单人数相同、其余人全相同, 只有写错的那一位不同."""
    if len(wrong) < 2 or len(wrong) != len(right) or set(wrong) & right_keys or set(right) & wrong_keys:
        return False
    a, b = sorted(k for k in wrong if k not in wrong_keys), sorted(k for k in right if k not in right_keys)
    return len(a) == len(wrong) - 1 and a == b


def _page_films(pages: Mapping[str, ActorMetadata]) -> dict[str, set[str]]:
    """站 -> 这一页作品表的番号 (折叠后)."""
    return {site: {fold_number(n) for n in page.film_numbers if n} for site, page in pages.items()}


async def _third_person(
    repo: Repository, listed: Mapping[str, list[str]], wrong_keys: set[str], right_keys: set[str], ids: set[int]
) -> bool:
    """有来源的名单在写错的那一位的位置上署了库里第三个人 (其余人全相同)."""
    for wrong in [keys for keys in listed.values() if set(keys) & wrong_keys]:
        rest = set(wrong) - wrong_keys
        for other in listed.values():
            extra = set(other) - rest
            if not rest or len(other) != len(wrong) or set(other) & (wrong_keys | right_keys) or len(extra) != 1:
                continue
            if any(a.id not in ids for a in await repo.find_actors_like_name(next(iter(extra)))):
                return True
    return False


async def miscredit_basis(repo: Repository, updater: StageNameUpdater, wrong: Actor, other: Actor) -> str | None:
    """``wrong`` 是不是影片名单把 ``other`` 写错一个字建出来的: 是时返回依据, 否则 ``None``. 要有多人片, 只有单人片的归 ``merge_basis``.

    两人展示名极像、都不是通用名; ``wrong`` 没有自己的身份, 片 (库里的加它采信页作品表的) 不超过 ``_MAX_WRONG_FILMS`` 部;
    一个站写了谁 = 它的影片名单列着, 或它给那个人立的采信页作品表列着 (按罗马字归页的站不作 ``other`` 的凭据);
    每一部都有来源组写成 ``other`` 而不写 ``wrong``, 且多过同时列两人的组; 写 ``other`` 的组不少于只写 ``wrong`` 的组;
    官方来源 (``OFFICIAL_ACTOR_SITES``) 在任一部里同列两人、或同列两人的组达到 ``_CO_LISTED_LIMIT`` 个的不合;
    指向 ``other`` 的组合计三个以上, 或两个且有一部的整份名单只差这一位; 并多过只写 ``wrong`` 的组; 没有反证 (``_against``).
    最近一次没有再查的站留着的名单也算 (``cast_keys`` 的 ``kept``): 一部片的出演名单不随时间变."""
    if wrong.id is None or other.id is None or wrong.id == other.id or not alike_names(wrong.name, other.name):
        return None
    if any(is_generic_name(a.name) for a in (wrong, other)) or await _has_own_identity(repo, wrong):
        return None
    films = {fold_number(number): (number, raw) for number, raw in await repo.get_actor_film_raws(wrong.id)}
    mine = await _accepted_pages(repo, wrong)
    for page in mine.values():
        for number in page.film_numbers:
            if number:
                films.setdefault(fold_number(number), (number, {}))
    if not films or len(films) > _MAX_WRONG_FILMS:
        return None
    if not any(len(keys) > 1 for _, raw in films.values() for keys in cast_keys(raw, kept=True).values()):
        return None  # 只有单人片的按 ``merge_basis`` 判
    theirs = await _accepted_pages(repo, other)
    wrong_pages = _page_films(mine)
    right_pages = {s: found for s, found in _page_films(theirs).items() if s not in NAME_KEYED_SITES}
    assert wrong.id is not None and other.id is not None
    wrong_keys = {identity_key(n) for n in (wrong.name, *await repo.get_actor_aliases(wrong.id))} - {""}
    right_names = [a for a in await repo.get_actor_aliases(other.id) if not is_generic_name(a)]
    right_keys = {identity_key(n) for n in (other.name, *right_names)} - wrong_keys - {""}
    pointing: set[str] = set()
    only_wrong: set[str] = set()
    co_listed: set[str] = set()
    full: str | None = None
    notes: list[str] = []
    for folded, (number, raw) in sorted(films.items()):
        listed = cast_keys(raw, kept=True)
        own_pages = sorted(s for s, found in wrong_pages.items() if folded in found)
        pages = sorted(s for s, found in right_pages.items() if folded in found)
        written_wrong = {_group(s) for s, keys in listed.items() if wrong_keys & set(keys)}
        written_wrong |= {_group(s) for s in own_pages}
        written_right = {_group(s) for s, keys in listed.items() if right_keys & set(keys)}
        written_right |= {_group(s) for s in pages}
        both = written_wrong & written_right
        right = written_right - written_wrong
        if not right or (both and len(both) >= len(right)) or len(written_right) < len(written_wrong - written_right):
            return None
        same_list = {
            s.split(":", 1)[0] for s, keys in listed.items() if wrong_keys & set(keys) and right_keys & set(keys)
        } | (set(own_pages) & set(pages))
        co_listed |= both | {_group(s) for s in same_list}
        if same_list & OFFICIAL_ACTOR_SITES or len(co_listed) >= _CO_LISTED_LIMIT:
            return None
        if await _third_person(repo, listed, wrong_keys, right_keys, {wrong.id, other.id}):
            return None
        pointing |= right
        only_wrong |= written_wrong - written_right
        if full is None and any(
            _same_but_one(a, b, wrong_keys, right_keys)
            for a in listed.values()
            if wrong_keys & set(a)
            for b in listed.values()
            if right_keys & set(b)
        ):
            full = number
        sites = [s for s, keys in listed.items() if right_keys & set(keys) and not wrong_keys & set(keys)]
        wrong_sites = [s for s, keys in listed.items() if wrong_keys & set(keys)]
        notes.append(
            f"{number}: {'、'.join(sites) or '名单没有来源'} 写「{other.name}」"
            + (f", {'、'.join(pages)} 的页面作品表列着" if pages else "")
            + (f", {'、'.join(wrong_sites)} 列着「{wrong.name}」" if wrong_sites else "")
        )
    enough = len(pointing) >= _MIN_MERGE_GROUPS or (len(pointing) >= _FULL_MATCH_GROUPS and full is not None)
    if not enough or len(pointing) <= len(only_wrong):
        return None
    if await _against(repo, updater, wrong, other, theirs, co_listed_ok=True):
        return None
    matched = f"; {full} 的整份名单只差这一位" if full else ""
    return f"{'; '.join(notes)}{matched}; {len(pointing)} 个独立来源组指向「{other.name}」, 没有反证"


async def miscredit_merge(
    repo: Repository, updater: StageNameUpdater, first: Actor, second: Actor
) -> tuple[Actor, Actor, str] | None:
    """两个方向各按 ``miscredit_basis`` 判一次: ``(并掉的那位, 留下名字的那位, 依据)``; 两个方向都成立时不合."""
    found = [
        (wrong, other, basis)
        for wrong, other in ((first, second), (second, first))
        if (basis := await miscredit_basis(repo, updater, wrong, other)) is not None
    ]
    return found[0] if len(found) == 1 else None


def describe_votes(films: Sequence[NamesakeVote]) -> str:
    """番号与各站写的名字 (最多三部)."""
    return "; ".join(
        f"{film.number}: " + "、".join(f"{site} 写「{name}」" for site, name in sorted(film.written.items()))
        for film in films[:3]
    )
