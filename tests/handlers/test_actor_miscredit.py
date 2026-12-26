"""(fork) 名单写错一个字建出来的演员并回 (``miscredit_merge``); 影片侧佐证收进来的另一位的页面 (``borrowed_pages``) 与「不是同一人」."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_identity import FilmRefs, SiteStatus, identity_key, resolve_site_results
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetDedupSource, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos import ActorIdentityDraft
from amane.handlers.actor_borrowed_name import borrowed_pages, separate_people
from amane.handlers.actor_cast_namesake import miscredit_merge
from amane.handlers.actor_stage_name import StageNameUpdater
from amane.handlers.actor_withdraw import untrusted_sites_of
from amane.handlers.rule_targets import ACTOR_TARGETS

if TYPE_CHECKING:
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("casts", "merged"),
    [
        (_BASE, True),  # 两组加一份只差这一位的名单
        ({**_BASE, "nagae": [_WRONG]}, False),  # 两组, 没有整份对得上的名单
        ({**_BASE, "nagae": [_WRONG], "avbase": [_RIGHT]}, True),  # 三组
        ({"dmm": [_RIGHT, _WRONG], "javbus": [_RIGHT, _WRONG], "avbase": [_RIGHT]}, False),  # 多数来源同列两人
        ({**_BASE, "javlibrary": ["架空第三者", _MATE]}, False),  # 有来源在这一位上署了第三个人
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


_HERS, _THEIRS, _OTHER = "架空甲子", "架空丙美", "架空丁香"
"""本人展示名、别人那页的主名 (另一位的别名)、另一位的展示名."""


def _page(name: str, *, films: tuple[str, ...] = (), aliases: tuple[str, ...] = (), ident: str = "") -> ActorMetadata:
    return ActorMetadata(
        name=name, aliases=list(aliases), film_numbers=list(films), source_url=f"https://example.test/{ident}"
    )


async def _borrowed_setup(repo: Repository, casts: dict[str, list[str]]) -> tuple[Actor, Actor]:
    await _film(repo, "ZZT-001", [_HERS], casts)
    await repo.upsert_metadata("ZZT-002", actors=[_OTHER])
    hers, other = await _actor(repo, _HERS), await _actor(repo, _OTHER)
    assert other.id is not None
    await repo.save_actor(other, aliases=[_THEIRS])
    page = _page(_THEIRS, films=("ZZT-002",))
    await repo.update_actor(other.id, raw={"avbase": page.model_dump(mode="json")})
    await repo.replace_actor_identity_records(
        other.id,
        [ActorIdentityDraft("avbase", "confirmed", "accepted", 1, 1, "", {"matched_numbers": ["zzt002"]}, None)],
    )
    return hers, await _actor(repo, _OTHER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("casts", "own_aliases", "borrowed"),
    [
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS]}, (), True),
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS], "javbus": [_THEIRS]}, (), False),  # 写页面主名的不比写她的少
        ({"javlibrary": [_HERS], "avwiki": [_THEIRS]}, (_THEIRS,), False),  # 她自己核对通过的页面也列着这个名字
    ],
)
async def test_page_of_another_actor_is_recognised(
    repo: Repository, casts: dict[str, list[str]], own_aliases: tuple[str, ...], borrowed: bool
) -> None:
    hers, _ = await _borrowed_setup(repo, casts)
    assert hers.id is not None
    pages = {"minnano": _page(_THEIRS), "avbase": _page(_HERS, films=("ZZT-001",), aliases=own_aliases)}
    found = await borrowed_pages(repo, hers.id, _HERS, {"minnano": ["zzt001"]}, pages, {"avbase"})
    assert found == ({"minnano": _OTHER} if borrowed else {})


@pytest.mark.asyncio
async def test_borrowed_page_holder_is_picked_for_the_rerun(repo: Repository) -> None:
    hers, other = await _borrowed_setup(repo, {"javlibrary": [_HERS], "avwiki": [_THEIRS]})
    assert hers.id is not None and other.id is not None
    raw = {"minnano": _page(_THEIRS), "avbase": _page(_HERS, films=("ZZT-001",))}
    await repo.update_actor(hers.id, raw={s: m.model_dump(mode="json") for s, m in raw.items()})
    detail = {"cast_name": _THEIRS, "cast_matched_numbers": ["zzt001"]}
    await repo.replace_actor_identity_records(
        hers.id, [ActorIdentityDraft("minnano", "confirmed", "accepted", 1, 0, "", detail, None)]
    )
    assert await ACTOR_TARGETS["actor-borrowed-name"](repo, [hers.id, other.id]) == {hers.id}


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


async def _pages_of(repo: Repository, actor: Actor, pages: dict[str, ActorMetadata]) -> Actor:
    assert actor.id is not None
    await repo.update_actor(actor.id, raw={s: m.model_dump(mode="json") for s, m in pages.items()})
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft(s, "none", "accepted", 0, 0, "", {}, None) for s in pages]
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
