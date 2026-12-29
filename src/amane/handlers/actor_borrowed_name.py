"""(fork) 影片侧佐证收进来的资料页其实是库里另一位的, 以及据此记「不是同一人」.

影片侧佐证 (``assess_film_overlap`` 的 ``cast_name``) 只要有一个站的名单写着页面主名就算核对通过. 一部片里某站把她写成另一位演员的名字时,
那一位的资料页就被收给了她, 生日、身材、别名跟着过来. 这里按两条认出这种页面 (``borrowed_pages``):

1. 页面主名不是她的展示名, 她自己作品核对通过的页面也没列着它; 它是库里另一位的展示名或别名, 那一位有作品核对通过的页面列着它;
2. 作佐证的名字就是页面主名, 那些片里写它的来源组数大于 0, 且写她展示名的独立来源组 (她主名就是展示名、作品表列着这部片的页面也算) 更多.

这样得出的只是可疑页: 改名的人也是这个样子. 假设这些页不算她的, 两人确实各有各的页面 (``separate_people``) 才当成另一位的页面撤掉.
撤掉之后记「不是同一人」还要一条正面反证 (``decline_basis``): 各立一页只说明没人把两人连起来. 现在只认同一部片的网上出演名单
里两个展示名作为两个人并列. 提审与重审共用.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import FILL_ONLY, SiteStatus, identity_key, source_group
from ..aggregate.actor_site_ids import credit_parts
from ..aggregate.name_keyed_pages import NOT_OWN_PAGE_SITES
from ..aggregate.name_strength import is_generic_name, is_weak_name
from ..aggregate.stale import REASON_NOT_FETCHED, STALE_MARK, current_sources, is_identity_marked
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..db.alias_films import DECLINE_PREFIX  # (fork) 前缀在 db 层定义, 别名改认也用它
from ..db.models import FacetDedupStatus, FacetKind
from ..enums import SiteName
from ..parsing.actor_name import year_marked_base
from ..utils.name_key import match_key
from ..utils.name_variants import has_kana, kana_key

if TYPE_CHECKING:
    from ..db.models import Actor
    from ..db.repository import Repository

__all__ = [
    "DECLINE_PREFIX",
    "MIN_ALIKE_LEN",
    "PAGE_ONLY_MARKER",
    "accepted_pages",
    "alike_names",
    "blocked_by_rival",
    "borrowed_pages",
    "cast_keys",
    "co_listed_films",
    "decline_basis",
    "dmm_apart",
    "reopen_page_only_declines",
    "separate_people",
    "source_unit",
    "stored_borrowed",
]

PAGE_ONLY_MARKER = "给两人各立一页 ("
"""``separate_people`` 写的依据里的固定字样, 认「只凭各立一页记的不是同一人」."""

MIN_ALIKE_LEN = 3
_SEPARATE_GROUPS = 3


def alike_names(a: str, b: str) -> bool:
    """两个名字极像: 比对键等长 (至少 ``MIN_ALIKE_LEN``) 只差一个字, 或假名读音相同."""
    ka, kb = match_key(a), match_key(b)
    if len(ka) == len(kb) >= MIN_ALIKE_LEN and sum(x != y for x, y in zip(ka, kb, strict=True)) == 1:
        return True
    return has_kana(a) and has_kana(b) and kana_key(a) == kana_key(b)


async def dmm_apart(repo: Repository, a: Actor, b: Actor) -> bool:
    """两人都有影片署名给的 DMM 女优编号 (``dmm`` 与 ``r18dev`` 是同一套) 且没有一个相同.

    这里不限「以展示名署名」(``get_actor_dmm_ids``): 它只用来拦合并、保护两个极像的名字, 不把任何页面认给谁;
    改过名的人 r18dev 只用旧名署名, 限了会丢掉保护."""
    assert a.id is not None and b.id is not None
    found: list[set[str]] = []
    for actor_id in (a.id, b.id):
        ids = await repo.get_actor_site_ids(actor_id)
        found.append({v for site in ("dmm", "r18dev") for raw in ids.get(site, ()) if (v := normalize_id("dmm", raw))})
    first, second = found
    return bool(first and second and not first & second)


def source_unit(site: str) -> str:
    """数独立来源用的组: 去掉语言后缀后按 ``source_group``."""
    return source_group(site.split(":", 1)[0])


def _not_asked_again(snapshot: object) -> bool:
    """最近一次没有再查这个站 (``REASON_NOT_FETCHED``), 留着的是上次真正取到的; 取失败、同号分不清、线索对不上、身份未放行的不在内."""
    if not isinstance(snapshot, Mapping) or is_identity_marked(snapshot):
        return False
    mark = snapshot.get(STALE_MARK)
    return isinstance(mark, Mapping) and mark.get("reason") == REASON_NOT_FETCHED


def cast_keys(raw: Mapping[str, object] | None, *, kept: bool = False) -> dict[str, list[str]]:
    """站快照 (键可带语言后缀) -> 出演名单的名字比对键; 旧 NFO、过期与身份未放行的快照、空名单不算.

    ``kept``: 最近一次没有再查的站也算 (``_not_asked_again``)."""
    out: dict[str, list[str]] = {}
    sources = current_sources(raw)
    if kept:
        sources |= {key: snap for key, snap in (raw or {}).items() if _not_asked_again(snap)}
    for source, snapshot in sorted(sources.items()):
        entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if source.split(":", 1)[0] == SiteName.LOCAL_NFO.value or not isinstance(entries, list):
            continue
        keys = [
            key
            for entry in entries
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
            if (key := identity_key(entry["name"]))
        ]
        if keys:
            out[source] = keys
    return out


async def accepted_pages(repo: Repository, actor: Actor) -> dict[str, tuple[ActorMetadata, Mapping[str, object]]]:
    """采信着的资料页与身份记录依据 (只凭生日认回来的 ``FILL_ONLY`` 页与旧 NFO 不算)."""
    assert actor.id is not None
    pages: dict[str, tuple[ActorMetadata, Mapping[str, object]]] = {}
    for record in await repo.list_actor_identity_records(actor.id):
        if record.status != SiteStatus.ACCEPTED or record.detail.get(FILL_ONLY) or record.site == SiteName.LOCAL_NFO:
            continue
        with suppress(ValueError):  # 没有快照或旧快照解析不出就当没有
            pages[record.site] = (ActorMetadata.model_validate((actor.raw or {}).get(record.site)), record.detail)
    return pages


def _page_keys(meta: ActorMetadata) -> set[str]:
    return {key for n in (meta.name, meta.current_name, *meta.aliases) if n and (key := identity_key(n))}


def _main_keys(meta: ActorMetadata) -> set[str]:
    return {key for n in (meta.name, meta.current_name) if n and (key := identity_key(n))}


def _same_page(site: str, first: ActorMetadata | None, second: ActorMetadata | None) -> bool:
    """两份快照是不是同一个外部页 (同站的编号或网址相同)."""
    if first is None or second is None:
        return False
    one, two = (str(m.provider_ids.get(site) or m.source_url or "") for m in (first, second))
    return bool(one) and one == two


def _snapshots(actor: Actor) -> dict[str, ActorMetadata]:
    found: dict[str, ActorMetadata] = {}
    for site, payload in (actor.raw or {}).items():
        with suppress(ValueError):
            found[site] = ActorMetadata.model_validate(payload)
    return found


async def blocked_by_rival(repo: Repository, actor: Actor, rival_id: int, site: str, meta: ActorMetadata) -> bool:
    """两人都收着这一页、而两人的合并审核还没结: 页面写的只是对方的名字时返回 ``True`` (本演员这一页先不用, 等审核结案).

    名字只认展示名和各自独有的采用页上写的 (共有的这一页不能证明自己是谁的). 先比页面主名; 两边都对不上再加上页面别名里
    的非通用名 (汉字与假名写法不做读音等同); 还都对不上时, 看页面列着谁的完整展示名."""
    rival = await repo.get_actor(rival_id)
    if rival is None:
        return False
    rows, _ = await repo.list_facet_dedup_reviews(
        statuses=[FacetDedupStatus.PENDING], kind=FacetKind.ACTOR, limit=1_000_000
    )
    if not any({actor.name, rival.name} <= set(row.names) for row in rows):
        return False
    main = _main_keys(meta)
    listed = main | {
        key for n in meta.aliases if not (is_weak_name(n) or is_generic_name(n)) and (key := identity_key(n))
    }

    async def names_of(who: Actor, other: Actor) -> set[str]:
        theirs = _snapshots(other)
        keys = {identity_key(who.name)}
        for name, (page, _) in (await accepted_pages(repo, who)).items():
            if not _same_page(name, page, theirs.get(name)) and not (name == site and _same_page(name, page, meta)):
                keys |= _page_keys(page)
        return keys

    def listed_in_full(who: Actor) -> bool:
        return not (is_weak_name(who.name) or is_generic_name(who.name)) and identity_key(who.name) in _page_keys(meta)

    own, theirs = await names_of(actor, rival), await names_of(rival, actor)
    mine, hers = bool(main & own), bool(main & theirs)
    if not mine and not hers:
        mine, hers = bool(listed & own), bool(listed & theirs)
    if not mine and not hers:
        mine, hers = listed_in_full(actor), listed_in_full(rival)
    return hers and not mine


def _person_ids(found: Iterable[Mapping[str, str]]) -> set[tuple[str, str]]:
    return {(k, v) for one in found for k, raw in one.items() if (v := normalize_id(k, raw))}


def _films(numbers: Collection[str]) -> set[str]:
    return {fold_number(n) for n in numbers if n}


async def _owner_of(repo: Repository, actor_id: int, name: str) -> Actor | None:
    """库里另一位的展示名或别名是 ``name``, 且那一位有作品核对通过的页面列着它: 返回那一位."""
    key = identity_key(name)
    for other in await repo.find_actors_like_name(name, exclude_id=actor_id):
        if other.id is None or other.id == actor_id:
            continue
        for meta, detail in (await accepted_pages(repo, other)).values():
            if detail.get("matched_numbers") and key in _page_keys(meta):
                return other
    return None


async def borrowed_pages(
    repo: Repository,
    actor_id: int,
    display_name: str,
    cast_pages: Mapping[str, tuple[str, Collection[str]]],
    pages: Mapping[str, ActorMetadata | None],
    verified: Collection[str],
) -> dict[str, str]:
    """只靠影片侧佐证核对通过、其实属于库里另一位的站 -> 那一位的展示名 (判据见模块说明).

    ``cast_pages``: 影片侧佐证的站 -> (作佐证的名字, 番号); ``pages``: 本次全部站点结果; ``verified``: 作品表直接对上她影片的站."""
    display = identity_key(display_name)
    own: set[str] = set()
    for site in verified:
        if (meta := pages.get(site)) is not None:
            own |= _page_keys(meta)
    suspects: dict[str, Actor] = {}
    films: list[tuple[str, dict[str, object]]] | None = None
    for site, (cast_name, numbers) in cast_pages.items():
        meta = pages.get(site)
        if meta is None or not meta.name or not (main := identity_key(meta.name)):
            continue
        if not display or display in _main_keys(meta) or main in own or identity_key(cast_name) != main:
            continue
        if (owner := await _owner_of(repo, actor_id, meta.name)) is None:
            continue
        if films is None:
            films = await repo.get_actor_film_raws(actor_id)
        wanted = _films(numbers)
        hers = theirs = 0
        for number, raw in films:
            if (folded := fold_number(number)) not in wanted:
                continue
            listed = cast_keys(raw)
            mine = {source_unit(s) for s, keys in listed.items() if display in keys}
            mine |= {
                source_unit(s)
                for s, m in pages.items()
                if m is not None and display in _main_keys(m) and folded in _films(m.film_numbers)
            }
            hers += len(mine)
            theirs += len({source_unit(s) for s, keys in listed.items() if main in keys})
        if hers > theirs > 0:
            suspects[site] = owner
    actor = await repo.get_actor(actor_id) if suspects else None
    if actor is None:
        return {}
    apart: dict[int | None, bool] = {}
    for owner in suspects.values():  # 按另一位分组判 (一次可能有两位); 哪一组的可疑页都先不算她的
        if owner.id not in apart:
            apart[owner.id] = await separate_people(repo, actor, owner, pages=pages, without=suspects) is not None
    return {site: owner.name for site, owner in suspects.items() if apart[owner.id]}


async def stored_borrowed(repo: Repository, actor: Actor) -> dict[str, str]:
    """按库里的快照与身份记录判 ``borrowed_pages`` (规则重跑的选人用)."""
    assert actor.id is not None
    records = [r for r in await repo.list_actor_identity_records(actor.id) if r.status == SiteStatus.ACCEPTED]
    pages: dict[str, ActorMetadata | None] = {}
    for site, payload in (actor.raw or {}).items():
        with suppress(ValueError):
            pages[site] = ActorMetadata.model_validate(payload)
    trusted = await repo.trusted_actor_sites(actor.id)
    cast_pages: dict[str, tuple[str, list[str]]] = {}
    for record in records:
        numbers, name = record.detail.get("cast_matched_numbers"), record.detail.get("cast_name")
        if (
            isinstance(numbers, list)
            and isinstance(name, str)
            and record.site not in trusted
            and not record.detail.get("adopted")
        ):
            cast_pages[record.site] = (name, [str(n) for n in numbers])
    verified = {r.site for r in records if r.detail.get("matched_numbers")}
    return await borrowed_pages(repo, actor.id, actor.name, cast_pages, pages, verified)


async def separate_people(
    repo: Repository,
    first: Actor,
    second: Actor,
    *,
    pages: Mapping[str, ActorMetadata | None] | None = None,
    without: Collection[str] = (),
) -> str | None:
    """两位是否能记「不是同一人」: 三个以上独立来源组给两人各立一页 (编号或网址不同, ``NOT_OWN_PAGE_SITES`` 的站不算), 没有一致的人物编号,
    作品不重叠, 采信的页面也没有一页列着对方的展示名; 两个展示名极像 (``alike_names``) 的还要 DMM 女优编号不同. 成立时返回依据.

    ``pages``: ``first`` 这次取到、还没存库的站点结果 (盖在采信页上; 还没有身份记录的站也算她的).
    ``without``: 假设这些站的页面不是 ``first`` 的: 页面的编号、作品表、名字都不算, ``first.provider_ids`` 里只比别的页面也写着的."""
    assert first.id is not None and second.id is not None
    if alike_names(first.name, second.name) and not await dmm_apart(repo, first, second):
        return None
    mine = {s: m for s, (m, _) in (await accepted_pages(repo, first)).items()}
    if pages:
        recorded = {r.site for r in await repo.list_actor_identity_records(first.id)}
        for site, meta in pages.items():
            if meta is not None and site != SiteName.LOCAL_NFO and (site in mine or site not in recorded):
                mine[site] = meta
    theirs = {s: m for s, (m, _) in (await accepted_pages(repo, second)).items()}
    held = {**_snapshots(first), **{s: m for s, m in (pages or {}).items() if m is not None}}
    # 两人同时收着的页两边都不算证据: 这一页是谁的正是要判的
    shared = {s: m for s, m in theirs.items() if _same_page(s, m, held.get(s))}
    shared_ids = _person_ids([{s: str(m.provider_ids[s])} for s, m in shared.items() if m.provider_ids.get(s)])
    mine = {s: m for s, m in mine.items() if s not in without and s not in shared}
    theirs = {s: m for s, m in theirs.items() if s not in shared}
    people = [(first, mine), (second, theirs)]
    for (_, found), other in ((people[0], second), (people[1], first)):
        if any(identity_key(other.name) in _page_keys(m) for m in found.values()):
            return None
    ids: list[set[tuple[str, str]]] = []
    films: list[set[str]] = []
    for actor, found in people:
        assert actor.id is not None
        from_pages = _person_ids(m.provider_ids for m in found.values())
        stored = _person_ids([actor.provider_ids or {}])
        if without and actor is first:
            stored &= from_pages
        stored -= shared_ids - from_pages
        ids.append(stored | from_pages)
        films.append(
            _films(await repo.get_actor_film_numbers(actor.id)).union(*(_films(m.film_numbers) for m in found.values()))
        )
    if ids[0] & ids[1] or films[0] & films[1]:
        return None
    apart: dict[str, list[str]] = {}
    for site in sorted((mine.keys() & theirs.keys()) - NOT_OWN_PAGE_SITES):
        one, two = (str(m.provider_ids.get(site) or m.source_url or "") for m in (mine[site], theirs[site]))
        if not one or not two:
            continue
        if one == two:
            return None
        apart.setdefault(source_group(site), []).append(site)
    if len(apart) < _SEPARATE_GROUPS:
        return None
    sites = "、".join(site for found_sites in apart.values() for site in found_sites)
    return f"{sites} 给两人各立一页 ({len(apart)} 个独立来源组), 作品不重叠, 没有一致的人物编号"


def _listed_apart(entries: list[object], first: str, second: str) -> bool:
    """一份出演名单里两个名字是两个条目; 哪个条目把两个名字写在一起 (``甲（乙）``) 就说明它当成一个人, 不算."""
    hits: list[tuple[bool, bool]] = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, Mapping) else None
        if not isinstance(name, str):
            continue
        keys = {identity_key(part) for part in (name, *credit_parts(name))}
        hits.append((first in keys, second in keys))
    if any(a and b for a, b in hits):
        return False
    return any(a for a, _ in hits) and any(b for _, b in hits)


async def co_listed_films(repo: Repository, first: Actor, second: Actor) -> list[str]:
    """两人的影片里, 有网上来源 (不含旧 NFO、过期与身份未放行的快照) 的出演名单把两个展示名并列为两个人的番号."""
    assert first.id is not None and second.id is not None
    one, two = (identity_key(year_marked_base(a.name) or a.name) for a in (first, second))
    if not one or not two or one == two:
        return []
    found: set[str] = set()
    for actor_id in (first.id, second.id):
        for number, raw in await repo.get_actor_film_raws(actor_id):
            sources = current_sources(raw) | {k: s for k, s in raw.items() if _not_asked_again(s)}
            for source, snapshot in sources.items():
                entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                if source.split(":", 1)[0] == SiteName.LOCAL_NFO.value or not isinstance(entries, list):
                    continue
                if _listed_apart(entries, one, two):
                    found.add(number)
    return sorted(found)


async def decline_basis(
    repo: Repository,
    first: Actor,
    second: Actor,
    *,
    pages: Mapping[str, ActorMetadata | None] | None = None,
    without: Collection[str] = (),
) -> str | None:
    """能记「不是同一人」的依据: 两人各有各的页面 (``separate_people``) 且有同片并列的正面反证; 否则 ``None``."""
    if (why := await separate_people(repo, first, second, pages=pages, without=without)) is None:
        return None
    if not (films := await co_listed_films(repo, first, second)):
        return None
    return f"{why}; 网上出演名单把两人并列 ({'、'.join(films[:3])})"


async def reopen_page_only_declines(repo: Repository, actor_id: int) -> list[int]:
    """程序以前只凭「各立一页」记的「不是同一人」: 没有正面反证的改记撤回 (证据不足, 以后可再提出), 返回改了的行 id."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        return []
    done: list[int] = []
    for row_id, names in await repo.list_program_declines(actor.name, DECLINE_PREFIX, PAGE_ONLY_MARKER):
        people = await repo.get_actors_by_names(names)
        if len(people) != 2 or await co_listed_films(repo, people[0], people[1]):
            continue
        reason = "证据不足, 可重开: 两人各立一页只说明没有来源把两人连起来, 没有同片并列的正面反证; 两条目照旧分开"
        if await repo.withdraw_program_decline(row_id, reason):
            done.append(row_id)
    return done
