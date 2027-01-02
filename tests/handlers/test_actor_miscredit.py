"""(fork) 名单写错一个字建出来的演员并回 (``miscredit_merge``); 影片侧佐证收进来的另一位的页面 (``borrowed_pages``) 与「不是同一人」."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.actor_identity import (
    FilmRefs,
    PageClaim,
    SiteStatus,
    build_film_refs,
    identity_key,
    resolve_site_results,
)
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import ActorAlias, ActorIdentityRecord, FacetDedupSource, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos import ActorIdentityDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_borrowed_name import (
    DECLINE_PREFIX,
    blocked_by_rival,
    borrowed_pages,
    co_listed_films,
    decline_basis,
    reopen_page_only_declines,
    separate_people,
)
from amane.handlers.actor_cast_namesake import miscredit_merge
from amane.handlers.actor_scrape import ActorScrapeHandler, _rescued_by_dmm_id
from amane.handlers.actor_stage_name import StageNameUpdater
from amane.handlers.actor_withdraw import untrusted_sites_of
from amane.handlers.models import ActorScrapePayload
from amane.handlers.rule_targets import ACTOR_TARGETS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.db.models import Actor
    from amane.db.repository import Repository

_RIGHT, _WRONG, _MATE = "架空沙耶", "架空沙那", "架空乙子"


async def _actor(repo: Repository, name: str) -> Actor:
    [actor] = await repo.get_actors_by_names([name])
    return actor


async def _film(
    repo: Repository, number: str, linked: list[str], casts: dict[str, list[str]], stale: dict[str, str] | None = None
) -> None:
    raw: dict[str, dict[str, object]] = {
        site: {"number": number, "actors": [{"name": n} for n in names]} for site, names in casts.items()
    }
    for site, reason in (stale or {}).items():
        raw[site]["_stale"] = {"at": "2026-01-01T00:00:00+00:00", "reason": reason}
    await repo.upsert_metadata(number, actors=linked, raw=raw)


async def _merge(repo: Repository) -> tuple[str, str] | None:
    updater = StageNameUpdater(repo, HotSettings())
    found = await miscredit_merge(repo, updater, await _actor(repo, _RIGHT), await _actor(repo, _WRONG))
    return (found[0].name, found[1].name) if found else None


_BOTH_SPELLINGS = [_RIGHT, _WRONG, _MATE]
_BASE = {"dmm": [_RIGHT, _MATE], "javbus": [_RIGHT, _MATE], "nagae": [_WRONG, _MATE]}
_SINGLE = {s: [_RIGHT, _MATE] for s in ("javbus", "avbase", "javlibrary")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("casts", "merged"),
    [
        (_BASE, True),  # 两组加一份只差这一位的名单
        ({**_BASE, "nagae": [_WRONG]}, False),  # 两组, 没有整份对得上的名单
        ({**_BASE, "nagae": [_WRONG], "avbase": [_RIGHT]}, True),  # 三组
        ({"dmm": [_RIGHT, _WRONG], "javbus": [_RIGHT, _WRONG], "avbase": [_RIGHT]}, False),  # 多数来源同列两人
        ({**_BASE, "javlibrary": ["架空第三者", _MATE]}, False),  # 有来源在这一位上署了第三个人
        ({**_SINGLE, "javdb": [_RIGHT, _WRONG]}, True),  # 只有一个非官方组同列
        ({**_SINGLE, "dmm": [_RIGHT, _WRONG]}, False),  # 官方来源同列两人
        ({**_SINGLE, "javdb": [_RIGHT, _WRONG], "avwiki": [_RIGHT, _WRONG]}, False),  # 两个独立来源组同列
    ],
)
async def test_one_wrong_character_in_a_multi_cast(repo: Repository, casts: dict[str, list[str]], merged: bool) -> None:
    await repo.upsert_metadata("ZZT-002", actors=["架空第三者"])
    await _film(repo, "ZZT-001", _BOTH_SPELLINGS, casts)
    assert await _merge(repo) == ((_WRONG, _RIGHT) if merged else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "merged"), [("not_fetched", True), ("ambiguous", False), ("network", False)])
async def test_kept_cast_counts_only_when_the_site_was_not_asked_again(
    repo: Repository, reason: str, merged: bool
) -> None:
    casts = {"dmm": [_RIGHT], "javbus": [_RIGHT, _MATE], "avbase": [_RIGHT, _MATE], "javdb": [_WRONG]}
    await _film(repo, "ZZT-001", _BOTH_SPELLINGS, casts, {"javbus": reason, "avbase": reason})
    assert await _merge(repo) == ((_WRONG, _RIGHT) if merged else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["birthday", "site_id", "many_films", "rejected"])
async def test_miscredit_is_not_merged(repo: Repository, blocker: str) -> None:
    await _film(repo, "ZZT-001", _BOTH_SPELLINGS, _BASE)
    wrong = await _actor(repo, _WRONG)
    assert wrong.id is not None
    if blocker == "birthday":
        await repo.update_actor(wrong.id, birthday="1990-01-01")
    elif blocker == "site_id":
        await repo.update_actor(wrong.id, provider_ids={"minnano": "1"})
    elif blocker == "many_films":
        for number in ("ZZT-011", "ZZT-012", "ZZT-013"):
            await _film(repo, number, [_WRONG], _BASE)
    else:
        row = await repo.add_pending_facet_dedup(
            FacetGroupDraft(
                kind=FacetKind.ACTOR,
                names=[_WRONG, _RIGHT],
                suggested_canonical=_RIGHT,
                reason="x",
                source=FacetDedupSource.CAST_NAME,
            )
        )
        assert row is not None and row.id is not None
        await repo.reject_facet_dedup(row.id)
    assert await _merge(repo) is None


@pytest.mark.asyncio
async def test_miscredited_pair_is_picked_for_the_rerun(repo: Repository) -> None:
    await _film(repo, "ZZT-001", _BOTH_SPELLINGS, _BASE)
    ids = sorted([i for n in _BOTH_SPELLINGS if (i := (await _actor(repo, n)).id) is not None])
    mate = (await _actor(repo, _MATE)).id
    assert await ACTOR_TARGETS["actor-cast-miscredit"](repo, ids) == set(ids) - {mate}


class _Crawler:
    def __init__(self, meta: ActorMetadata):
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]):
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


async def _scrape(repo: Repository, actor_id: int, pages: dict[str, ActorMetadata]) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName(s) for s in pages], image_sites=[], download_images=False
        )
    )
    factory = _Factory({site: _Crawler(meta) for site, meta in pages.items()})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success, result.error


@pytest.mark.asyncio
async def test_film_listed_on_both_pages_of_one_site_counts_as_listed_together(repo: Repository) -> None:
    """库外片: 同一个站给两人立的页都列着它."""
    await _film(repo, "ZZT-001", _BOTH_SPELLINGS, _BASE)
    for name, ident in ((_WRONG, "w"), (_RIGHT, "r")):
        await _pages_of(repo, await _actor(repo, name), {"avbase": _page(name, films=("ZZT-020",), ident=ident)})
    assert await _merge(repo) is None


@pytest.mark.asyncio
async def test_each_film_needs_as_many_sources_for_the_right_name(repo: Repository) -> None:
    """三部片各一个不同的站写对的名字, 同样两个站都写另一个: 跨片并集够数也不合."""
    for number, site in (("ZZT-001", "avbase"), ("ZZT-002", "javlibrary"), ("ZZT-003", "avwiki")):
        casts = {"javdb": [_WRONG, _MATE], "javbus": [_WRONG, _MATE], site: [_RIGHT, _MATE]}
        await _film(repo, number, _BOTH_SPELLINGS, casts)
    assert await _merge(repo) is None


@pytest.mark.asyncio
async def test_solo_film_merge_can_be_undone(repo: Repository) -> None:
    """单人片署名的自动合并要存档: 撤销后两位和保留那位原来的字段都还原."""
    casts = {s: [_RIGHT] for s in ("avbase", "javbus", "javlibrary")}
    await _film(repo, "ZZT-001", [_WRONG], casts)
    await repo.upsert_metadata("ZZT-002", actors=[_RIGHT])
    wrong = await _actor(repo, _WRONG)
    assert wrong.id is not None
    await repo.update_actor(wrong.id, height=160, gender=ActorGender.FEMALE)  # minnano 只收女演员
    await _scrape(repo, wrong.id, {"minnano": ActorMetadata(name="架空无关")})
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR)
    [row] = [r for r in rows if r.status is FacetDedupStatus.AUTO_MERGED]
    assert row.id is not None and (await _actor(repo, _RIGHT)).height == 160
    assert await repo.undo_facet_group(row.id) is not None
    assert (await _actor(repo, _RIGHT)).height is None
    assert (await _actor(repo, _WRONG)).height == 160


_HERS, _THEIRS, _OTHER = "架空甲子", "架空丙美", "架空丁香"
"""本人展示名、别人那页的主名 (另一位的别名)、另一位的展示名."""


def _page(name: str, *, films: tuple[str, ...] = (), aliases: tuple[str, ...] = (), ident: str = "") -> ActorMetadata:
    return ActorMetadata(
        name=name, aliases=list(aliases), film_numbers=list(films), source_url=f"https://example.test/{ident}"
    )


_APART_SITES = ("avbase", "javstash", "av_league")
"""三个独立来源组."""


def _own_pages(name: str, mark: str, films: tuple[str, ...]) -> dict[str, ActorMetadata]:
    return {s: _page(name, films=films, ident=f"{mark}-{s}") for s in _APART_SITES}


async def _borrowed_setup(repo: Repository, casts: dict[str, list[str]], *, apart: bool = True) -> tuple[Actor, Actor]:
    """``apart``: 两人在三个独立来源组各有一页."""
    await _film(repo, "ZZT-001", [_HERS], casts)
    await repo.upsert_metadata("ZZT-002", actors=[_OTHER])
    hers, other = await _actor(repo, _HERS), await _actor(repo, _OTHER)
    assert hers.id is not None and other.id is not None
    await repo.save_actor(other, aliases=[_THEIRS])
    pages = _own_pages(_OTHER, "b", ("ZZT-002",))
    pages["avbase"] = _page(_THEIRS, films=("ZZT-002",), ident="b-avbase")
    if not apart:
        pages = {"avbase": pages["avbase"]}
    await _pages_of(repo, other, pages, matched=("zzt002",))
    if apart:
        await _pages_of(repo, hers, _own_pages(_HERS, "a", ("ZZT-001",)), matched=("zzt001",))
    return await _actor(repo, _HERS), await _actor(repo, _OTHER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("casts", "cast_name", "own_aliases", "apart", "borrowed"),
    [
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS]}, _THEIRS, (), True, True),
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS], "javbus": [_THEIRS]}, _THEIRS, (), True, False),  # 写主名的不更少
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS]}, _THEIRS, (_THEIRS,), True, False),  # 她核对通过的页面也列着
        ({"javlibrary": [_HERS], "avwiki": ["架空别名"]}, "架空别名", (), True, False),  # 靠别名佐证
        ({"javlibrary": [_HERS], "avwiki": ["架空别名"]}, _THEIRS, (), True, False),  # 没有来源写主名
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS]}, _THEIRS, (), False, False),  # 改名: 两人没有各自分立的页
    ],
)
async def test_page_of_another_actor_is_recognised(
    repo: Repository,
    casts: dict[str, list[str]],
    cast_name: str,
    own_aliases: tuple[str, ...],
    apart: bool,
    borrowed: bool,
) -> None:
    hers, _ = await _borrowed_setup(repo, casts, apart=apart)
    assert hers.id is not None
    avbase = _page(_HERS, films=("ZZT-001",), aliases=own_aliases, ident="a-avbase")
    pages = {"minnano": _page(_THEIRS, aliases=("架空别名",), ident="m"), "avbase": avbase}
    found = await borrowed_pages(repo, hers.id, _HERS, {"minnano": (cast_name, ["zzt001"])}, pages, {"avbase"})
    assert found == ({"minnano": _OTHER} if borrowed else {})


@pytest.mark.asyncio
async def test_borrowed_page_holder_is_picked_for_the_rerun(repo: Repository) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS], "avwiki": [_THEIRS]})
    assert hers.id is not None and other.id is not None
    pages = {**_own_pages(_HERS, "a", ("ZZT-001",)), "minnano": _page(_THEIRS, ident="m")}
    await repo.update_actor(hers.id, raw={s: m.model_dump(mode="json") for s, m in pages.items()})
    detail = {"cast_name": _THEIRS, "cast_matched_numbers": ["zzt001"]}
    await repo.replace_actor_identity_records(
        hers.id,
        [
            ActorIdentityDraft(s, "confirmed", "accepted", 1, 0, "", detail if s == "minnano" else {}, None)
            for s in pages
        ],
    )
    assert await ACTOR_TARGETS["actor-borrowed-name"](repo, [hers.id, other.id]) == {hers.id}


@pytest.mark.asyncio
async def test_scrape_drops_the_borrowed_page_and_declines_the_pair(repo: Repository) -> None:
    hers, _ = await _borrowed_setup(repo, {"javlibrary": [_HERS], "avwiki": [_THEIRS]}, apart=False)
    assert hers.id is not None
    other = await _actor(repo, _OTHER)
    theirs = _own_pages(_OTHER, "b", ("ZZT-002",))  # avbase 页主名是展示名, 别名列着另一位的名字
    theirs["avbase"] = _page(_OTHER, films=("ZZT-002",), aliases=(_THEIRS,), ident="b-avbase")
    await _pages_of(repo, other, theirs, matched=("zzt002",))
    await repo.update_actor(hers.id, gender=ActorGender.FEMALE)
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[_HERS, _OTHER],
        suggested_canonical=_HERS,
        reason="x",
        source=FacetDedupSource.CAST_NAME,
    )
    assert await repo.add_pending_facet_dedup(draft) is not None
    await _list_both(repo)
    pages = {**_own_pages(_HERS, "a", ("ZZT-001",)), "minnano": _page(_THEIRS, ident="m")}
    for _ in range(2):  # 再刮一遍结果不变
        await _scrape(repo, hers.id, pages)
        records = {r.site: r.status for r in await repo.list_actor_identity_records(hers.id)}
        assert records["minnano"] == SiteStatus.UNUSED
        assert all(records[s] == SiteStatus.ACCEPTED for s in _APART_SITES)
        rows, _total = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR)
        assert [r.status for r in rows] == [FacetDedupStatus.REJECTED]


@pytest.mark.asyncio
async def test_alike_names_are_never_declined_on_pages(repo: Repository) -> None:
    """展示名极像的两位各立三页也不记「不是同一人」(没有不同的 DMM 女优编号)."""
    await repo.upsert_metadata("ZZT-001", actors=[_RIGHT])
    await repo.upsert_metadata("ZZT-002", actors=[_WRONG])
    first = await _pages_of(repo, await _actor(repo, _RIGHT), _own_pages(_RIGHT, "a", ("ZZT-001",)))
    second = await _pages_of(repo, await _actor(repo, _WRONG), _own_pages(_WRONG, "b", ("ZZT-002",)))
    assert await separate_people(repo, first, second) is None


def test_borrowed_page_is_unused_and_its_names_withdrawn() -> None:
    results = {
        "avbase": _page(_HERS, films=("ZZT-001",)),
        "minnano": _page(_THEIRS, aliases=("架空旧名", _HERS)),
    }
    refs = FilmRefs(frozenset({"zzt001"}), cast_hits=((identity_key(_THEIRS), ("ZZT-001",)),))
    resolution = resolve_site_results(
        results, refs, display_name=_HERS, order=["avbase", "minnano"], borrowed={"minnano": _OTHER}
    )
    assert resolution.status["minnano"] is SiteStatus.UNUSED and "minnano" not in resolution.kept
    assert resolution.borrowed_names == (_THEIRS, "架空旧名")
    assert _THEIRS not in resolution.verified_names
    assert "cast_name" not in resolution.assessments["minnano"].detail
    assert untrusted_sites_of(resolution, {}) == {"minnano": "foreign"}


async def _pages_of(
    repo: Repository, actor: Actor, pages: dict[str, ActorMetadata], *, matched: tuple[str, ...] = ()
) -> Actor:
    assert actor.id is not None
    await repo.update_actor(actor.id, raw={s: m.model_dump(mode="json") for s, m in pages.items()})
    await repo.replace_actor_identity_records(
        actor.id,
        [
            ActorIdentityDraft(
                s, "none", "accepted", 0, 0, "", {"matched_numbers": list(matched)} if matched else {}, None
            )
            for s in pages
        ],
    )
    return await _actor(repo, actor.name)


@pytest.mark.asyncio
@pytest.mark.parametrize(("sites", "shared", "separate"), [(3, False, True), (2, False, False), (3, True, False)])
async def test_separate_pages_on_three_groups_decline_the_pair(
    repo: Repository, sites: int, shared: bool, separate: bool
) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS]})
    names = ("avbase", "javstash", "sougouwiki")[:sites]
    mine = {s: _page(_HERS, ident=f"a-{s}") for s in names}
    theirs = {s: _page(_OTHER, ident=f"b-{s}") for s in names}
    if shared:
        for pages in (mine, theirs):
            pages["avbase"] = pages["avbase"].model_copy(update={"provider_ids": {"minnano": "7"}})
    hers = await _pages_of(repo, hers, mine)
    other = await _pages_of(repo, other, theirs)
    why = await separate_people(repo, hers, other)
    assert (why is not None) is separate
    if why is None:
        return
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[_HERS, _OTHER],
        suggested_canonical=_HERS,
        reason="x",
        source=FacetDedupSource.CAST_NAME,
    )
    assert await repo.add_pending_facet_dedup(draft) is not None
    assert await repo.decline_pending_actor_pair([_HERS, _OTHER], why) == 1
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR)
    assert rows[0].status is FacetDedupStatus.REJECTED
    assert await repo.add_pending_facet_dedup(draft) is None  # 判过之后不再提


async def _list_both(repo: Repository, source: str = "javbus", *, names: tuple[str, ...] = (_HERS, _OTHER)) -> None:
    """另一位的一部片里, ``source`` 的出演名单列着 ``names``."""
    listed: dict[str, object] = {"actors": [{"name": name, "gender": "female"} for name in names]}
    await repo.upsert_metadata("ZZT-003", actors=[_OTHER], raw={source: listed})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "names", "countered"),
    [
        ("javbus", (_HERS, _OTHER), True),
        ("local_nfo", (_HERS, _OTHER), False),  # 旧 NFO 不算
        ("javbus", (f"{_HERS}（{_OTHER}）",), False),  # 一个条目写两个名字: 当成一个人
        ("javbus", (_HERS,), False),
    ],
)
async def test_declining_a_pair_needs_both_names_listed_as_two_people(
    repo: Repository, source: str, names: tuple[str, ...], countered: bool
) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS]})
    await _list_both(repo, source, names=names)
    assert bool(await co_listed_films(repo, hers, other)) is countered
    assert await separate_people(repo, hers, other) is not None
    assert (await decline_basis(repo, hers, other) is not None) is countered


@pytest.mark.asyncio
@pytest.mark.parametrize("countered", [False, True])
async def test_page_only_decline_is_reopened_without_counter_evidence(repo: Repository, countered: bool) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS]})
    assert hers.id is not None
    if countered:
        await _list_both(repo)
    draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[_HERS, _OTHER], reason="x", source=FacetDedupSource.CAST_NAME)
    assert await repo.add_pending_facet_dedup(draft) is not None
    why = await separate_people(repo, hers, other)
    assert why is not None
    assert await repo.decline_pending_actor_pair([_HERS, _OTHER], f"{DECLINE_PREFIX}{why}") == 1
    assert bool(await reopen_page_only_declines(repo, hers.id)) is not countered
    [row] = (await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR))[0]
    assert row.status is (FacetDedupStatus.REJECTED if countered else FacetDedupStatus.WITHDRAWN)
    assert (await repo.add_pending_facet_dedup(draft) is None) is countered  # 撤回的以后可再提出


@pytest.mark.asyncio
async def test_r18dev_ids_count_only_when_signed_with_the_display_name(repo: Repository) -> None:
    credits = [{"name": f"{_HERS}（架空旧名）", "source_person_id": "11"}]
    borrowed = [{"name": _THEIRS, "source_person_id": "22"}]
    await repo.upsert_metadata("ZZT-001", actors=[_HERS], raw={"r18dev:jp": {"actors": credits}})
    await repo.upsert_metadata("ZZT-002", actors=[_HERS], raw={"r18dev:jp": {"actors": borrowed}})
    actor = await _actor(repo, _HERS)
    assert actor.id is not None
    await repo.record_actor_site_ids([(_HERS, "r18dev", "11"), (_HERS, "r18dev", "22")])
    assert await repo.get_actor_dmm_ids(actor.id) == {"11"}
    await repo.record_actor_site_ids([(_HERS, "dmm", "33")])  # dmm 的照认; 两套是同一编号, 取并集
    assert await repo.get_actor_dmm_ids(actor.id) == {"11", "33"}
    assert (await repo.list_actor_dmm_ids())[actor.id] == {"11", "33"}


@pytest.mark.parametrize(("ids", "rescued"), [(("11",), ["wikipedia"]), (("11", "22"), []), ((), [])])
def test_dmm_id_rescues_only_pages_that_are_not_adopted(ids: tuple[str, ...], rescued: list[str]) -> None:
    """(fork) 编号一致只用来认回没采用的页; 已采用的页不换判定, 两个编号时一个都不用."""
    results = {
        "avbase": _page(_HERS, films=("ZZT-001",)),
        "wikipedia": ActorMetadata(name=_THEIRS, provider_ids={"fanza": "11"}),
    }
    refs = FilmRefs(frozenset({"zzt001"}))
    resolution = resolve_site_results(results, dict.fromkeys(results, refs), display_name=_HERS, order=[*results])
    assert resolution.status["wikipedia"] is not SiteStatus.ACCEPTED
    assert _rescued_by_dmm_id(results, resolution, ids) == rescued


@pytest.mark.asyncio
async def test_a_page_both_hold_is_no_evidence_and_waits_for_the_pending_merge(repo: Repository) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS], "avwiki": [_THEIRS]})
    shared = _page(_THEIRS, aliases=(_HERS,), films=("ZZT-001", "ZZT-002"), ident="mixed")
    theirs = {**_own_pages(_OTHER, "b", ("ZZT-002",)), "avbase": _page(_THEIRS, films=("ZZT-002",), ident="b-avbase")}
    await _pages_of(repo, other, {**theirs, "javdb": shared}, matched=("zzt002",))
    await _pages_of(repo, hers, {**_own_pages(_HERS, "a", ("ZZT-001",)), "javdb": shared}, matched=("zzt001",))
    hers, other = await _actor(repo, _HERS), await _actor(repo, _OTHER)
    assert hers.id is not None and other.id is not None
    await repo.save_actor(other, aliases=[_THEIRS])
    other = await _actor(repo, _OTHER)
    assert hers.id is not None and other.id is not None
    assert await separate_people(repo, hers, other) is not None  # 共有页不能否定「两人各立一页」
    assert not await blocked_by_rival(repo, hers, other.id, "javdb", shared)  # 没有待审的合并
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[_HERS, _OTHER],
        suggested_canonical=_HERS,
        reason="x",
        source=FacetDedupSource.SITE_ID,
    )
    assert await repo.add_pending_facet_dedup(draft) is not None
    # 页面主名是另一位采用页写着的名字: 本演员先不用, 另一位照用
    assert await blocked_by_rival(repo, hers, other.id, "javdb", shared)
    assert not await blocked_by_rival(repo, other, hers.id, "javdb", shared)


@pytest.mark.asyncio
async def test_a_shared_page_belongs_to_the_side_named_by_its_aliases(repo: Repository) -> None:
    """页面主名 (汉字写法) 两边都对不上时, 按页面别名里的非通用名认."""
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS]})
    shared = _page("架空別名", aliases=(_THEIRS,), ident="mixed")
    theirs = {**_own_pages(_OTHER, "b", ("ZZT-002",)), "avbase": _page(_THEIRS, ident="b-avbase"), "javdb": shared}
    await _pages_of(repo, other, theirs)
    hers = await _pages_of(repo, hers, {**_own_pages(_HERS, "a", ("ZZT-001",)), "javdb": shared})
    other = await _actor(repo, _OTHER)
    assert hers.id is not None and other.id is not None
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[_HERS, _OTHER],
        suggested_canonical=_HERS,
        reason="x",
        source=FacetDedupSource.SITE_ID,
    )
    assert await repo.add_pending_facet_dedup(draft) is not None
    assert await blocked_by_rival(repo, hers, other.id, "javdb", shared)
    assert not await blocked_by_rival(repo, other, hers.id, "javdb", shared)


def test_a_blocked_shared_page_confirms_nothing_and_proposes_the_merge() -> None:
    films = tuple(f"ZZT-0{i:02d}" for i in range(1, 9))
    pages: dict[str, ActorMetadata | None] = {
        "javdb": _page(_THEIRS, aliases=(_HERS,), films=films, ident="mixed"),
        "avwiki_perfect": _page(_HERS, films=films[1:], ident="a-avwiki"),
    }
    refs = build_film_refs([("ZZT-001", ["t"], "2020-01-01")])
    claims = {"javdb": [PageClaim(7, _THEIRS, True, blocks=True)]}
    res = resolve_site_results(pages, refs, display_name=_HERS, order=("javdb", "avwiki_perfect"), page_claims=claims)
    assert res.status["javdb"] is SiteStatus.HELD
    assert res.assessments["avwiki_perfect"].detail.get("cross_site_with") is None
    assert [(site, claim.actor_id) for site, claim in res.same_person_claims] == [("javdb", 7)]


def _split_pages(name: str, mark: str, films: tuple[str, ...]) -> dict[str, ActorMetadata]:
    """三个独立来源组各一页, 带站点编号 (avbase、javstash) 或各自的网址 (sougouwiki)."""
    ids = {"avbase": {"avbase": f"{mark}1"}, "javstash": {"javstash": f"{mark}-stash"}, "sougouwiki": {}}
    return {
        site: _page(name, films=films, ident=f"{mark}-{site}").model_copy(update={"provider_ids": pid})
        for site, pid in ids.items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("decided", [False, True])
async def test_borrowed_page_listing_both_names_is_proposed_not_merged(repo: Repository, decided: bool) -> None:
    """(fork) 判给另一位的页面也列着本人的展示名, 而三个来源组给两人各立一页: 提「可能同一人」待审, 不合并;
    用户判过不是同一人的不再提. 重审也不因「各有各的页面」撤掉."""
    from amane.reviews.rejudge.facet_dedup import FacetDedupRejudger
    from amane.reviews.rejudge.protocol import RejudgeOutcome

    await _film(repo, "ZZT-001", [_HERS], {"javlibrary": [_HERS], "avwiki": [_THEIRS]})
    await repo.upsert_metadata("ZZT-002", actors=[_OTHER])
    hers, other = await _actor(repo, _HERS), await _actor(repo, _OTHER)
    assert hers.id is not None and other.id is not None
    await repo.save_actor(other, aliases=[_THEIRS])
    shared = _page(_THEIRS, aliases=(_OTHER, _HERS), films=("ZZT-002", "ZZT-009"), ident="mixed").model_copy(
        update={"provider_ids": {"javdb": "Mm999"}}
    )
    theirs = _split_pages(_OTHER, "b", ("ZZT-002",))
    theirs["avbase"] = theirs["avbase"].model_copy(update={"name": _THEIRS, "current_name": _OTHER})
    await _pages_of(repo, await _actor(repo, _OTHER), {**theirs, "javdb": shared}, matched=("zzt002",))
    mine = _split_pages(_HERS, "a", ("ZZT-001",))
    await _pages_of(repo, hers, mine, matched=("zzt001",))
    await repo.update_actor(hers.id, gender=ActorGender.FEMALE)
    if decided:
        row = await repo.add_pending_facet_dedup(
            FacetGroupDraft(kind=FacetKind.ACTOR, names=[_HERS, _OTHER], reason="x", source=FacetDedupSource.SITE_ID)
        )
        assert row is not None and row.id is not None
        await repo.reject_facet_dedup(row.id)
    for _ in range(2):  # 再刮一遍结果不变
        await _scrape(repo, hers.id, {**mine, "javdb": shared})
        records = {r.site: r.status for r in await repo.list_actor_identity_records(hers.id)}
        assert records["javdb"] == SiteStatus.UNUSED  # 这一页仍是那一位的
        rows, _total = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR)
        assert [r.status for r in rows] == [FacetDedupStatus.REJECTED if decided else FacetDedupStatus.PENDING]
        assert {a.name for a in await repo.get_actors_by_names([_HERS, _OTHER])} == {_HERS, _OTHER}
    if decided:
        return
    [row] = rows
    assert set(row.names) == {_HERS, _OTHER}
    updater = StageNameUpdater(repo, HotSettings())
    check = await updater.pair_check(hers.id, other.id)
    assert check.same_page == ("javdb",) and check.settled is None
    assert check.apart_settled is not None  # 不看这一页时三个来源组仍把两人分开 (判这一页是谁的照旧)
    [verdict] = await FacetDedupRejudger(repo, HotSettings()).judge_rows([row])
    assert verdict.outcome is RejudgeOutcome.KEEP, verdict.reason
    assert await ACTOR_TARGETS["actor-same-page-pair"](repo, [hers.id, other.id]) == {hers.id, other.id}


def test_an_adopted_page_without_work_evidence_is_not_rejudged_by_dmm_id() -> None:
    """(fork, Q547) 带唯一 DMM 编号的已采用名字页只在编号表决里算支持, 不整页按编号重判 (生日等别的字段不放开)."""
    results = {
        "avbase": _page(_HERS, films=("ZZT-001",)),
        "wikipedia": ActorMetadata(name=_HERS, provider_ids={"fanza": "11"}),
    }
    refs = FilmRefs(frozenset({"zzt001"}))
    resolution = resolve_site_results(results, dict.fromkeys(results, refs), display_name=_HERS, order=[*results])
    assert resolution.status["wikipedia"] is SiteStatus.ACCEPTED
    assert _rescued_by_dmm_id(results, resolution, ("11",)) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_q327_rerun_picks_only_pages_that_carry_a_dmm_number(repo: Repository) -> None:
    """(fork, Q327) 重跑只挑只填空、带 DMM 编号、主名只由本站记过的页所属的演员."""
    ids = []
    for name, extra in (("架空甲", {"provider_ids": {"fanza": "1"}}), ("架空乙", {})):
        await repo.upsert_metadata(number=f"ZQ-{len(ids) + 1}", actors=[name])
        [actor] = await repo.get_actors_by_names([name])
        assert actor.id is not None
        actor.raw = {"wikipedia": {"name": f"{name}別", **extra}}
        await repo.save_actor(actor)
        async with repo._write_session() as session:
            session.add(ActorAlias(actor_id=actor.id, name=f"{name}別"))
            session.add(
                ActorIdentityRecord(
                    actor_id=actor.id, site="wikipedia", evidence="none", status="accepted", detail={"fill_only": True}
                )
            )
            await session.commit()
        ids.append(actor.id)
    assert await ACTOR_TARGETS["actor-q327-self-alias-dmm-page"](repo, ids) == {ids[0]}
