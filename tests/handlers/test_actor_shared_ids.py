"""(fork) 一个外部编号只归一位; 别名只差大小写 / 全半角只留一个."""

import dataclasses
from contextlib import asynccontextmanager

import pytest
from sqlmodel import select

from amane.aggregate.actor import AggregatedActor
from amane.aggregate.actor_dup import normalize_id
from amane.aggregate.actor_identity import (
    RIVAL_PAGE,
    Assessment,
    Evidence,
    PageClaim,
    Resolution,
    SiteStatus,
    build_film_refs,
    merge_actor_checked,
    resolve_site_results,
)
from amane.crawlers.actor import ActorMetadata
from amane.db import Repository
from amane.db.models import Actor, ActorCorrection, ActorIdentityRecord
from amane.db.repo_types import WriteMode
from amane.db.repos.actor_field_reviews import RestoredValues
from amane.handlers.actor_profile_fix import fix_profile

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_shared_provider_id_goes_to_the_one_with_evidence(repo: Repository) -> None:
    async with repo._write_session() as session:
        other = Actor(name="架空乙子", provider_ids={"tmdb": "5"})
        mine = Actor(name="架空甲子")
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None
    pages = {"avbase": ActorMetadata(name="架空甲子", film_numbers=["AAA-001"], provider_ids={"tmdb": "5"})}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name="架空甲子", order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    fixed = await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    assert fixed.provider_ids.get("tmdb") == "5"
    owner = await repo.get_actor(other.id)
    assert owner is not None and "tmdb" not in owner.provider_ids


async def test_aliases_differing_only_in_case_or_width_are_written_once(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="架空丙子")
        session.add(actor)
        await session.commit()
    assert actor.id is not None
    for alias in ("Hanako", "HANAKO", "Ｈａｎａｋｏ", "はなこ", "出所不明"):
        await repo.add_actor_alias_row(actor.id, alias)
    assert await repo.get_actor_aliases(actor.id) == ["Hanako", "はなこ"]


async def _scrape_page(repo: Repository, mine: Actor, page: ActorMetadata):
    pages = {"avbase": page}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=mine.name, order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    restored = await repo.restored_actor_values(mine.id or 0)
    return await fix_profile(repo, mine, merged, resolution, pages, restored)


async def test_hand_entered_id_of_the_other_actor_stays(repo: Repository) -> None:
    async with repo._write_session() as session:
        other, mine = Actor(name="架空丁子"), Actor(name="架空戊子")
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None
    await repo.update_actor(other.id, mode=WriteMode.MANUAL, provider_ids={"tmdb": "7"})
    page = ActorMetadata(name="架空戊子", film_numbers=["AAA-001"], provider_ids={"tmdb": "7"})
    fixed = await _scrape_page(repo, mine, page)
    assert "tmdb" not in fixed.provider_ids
    owner = await repo.get_actor(other.id)
    assert owner is not None and owner.provider_ids == {"tmdb": "7"}


async def test_values_removed_from_the_actor_are_recorded_and_stay_restored(repo: Repository) -> None:
    async with repo._write_session() as session:
        mine = Actor(name="架空己子", birthplace="どこかで育ちました。")
        session.add(mine)
        await session.commit()
    assert mine.id is not None
    page = ActorMetadata(name="架空己子", film_numbers=["AAA-001"], birthplace="どこかで育ちました。")
    pages = {"avbase": page}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=mine.name, order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    merged.birthplace = "どこかで育ちました。"
    await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    async with repo._session() as session:
        row = (await session.exec(select(ActorCorrection))).one()
    assert (row.target, row.old_value["value"]) == ("birthplace", "どこかで育ちました。")
    await repo.revert_actor_corrections(row.batch_id)
    actor = await repo.get_actor(mine.id)
    assert actor is not None and actor.birthplace == "どこかで育ちました。"
    again = await fix_profile(repo, actor, merged, resolution, pages, await repo.restored_actor_values(mine.id))
    assert again.birthplace == "どこかで育ちました。"


async def test_an_id_already_hers_stays_when_both_sides_have_evidence(repo: Repository, monkeypatch) -> None:
    async with repo._write_session() as session:
        other = Actor(name="架空庚子", provider_ids={"tmdb": "8"})
        mine = Actor(name="架空辛子", provider_ids={"tmdb": "8"})
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None

    async def evidence(*_args: object) -> int:
        return 20

    monkeypatch.setattr(repo, "provider_id_evidence", evidence)
    page = ActorMetadata(name="架空辛子", film_numbers=["AAA-001"], provider_ids={"tmdb": "8"})
    fixed = await _scrape_page(repo, mine, page)
    assert fixed.provider_ids.get("tmdb") == "8"
    owner = await repo.get_actor(other.id)
    assert owner is not None and owner.provider_ids == {"tmdb": "8"}


async def _claimed_page(repo: Repository, name: str, pages: dict[str, ActorMetadata]) -> int:
    """建一位采用着这些页面的演员 (快照与采用记录都在库里)."""
    raw = {site: page.model_dump(mode="json") for site, page in pages.items()}
    async with repo._write_session() as session:
        actor = Actor(name=name, raw=raw)
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        session.add_all(
            [ActorIdentityRecord(actor_id=actor.id, site=s, evidence="none", status="accepted") for s in pages]
        )
        await session.commit()
        return actor.id


async def _recompute(repo: Repository, actor_id: int) -> None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    pages = {site: ActorMetadata.model_validate(data) for site, data in (actor.raw or {}).items()}
    library = build_film_refs([("ZZZ-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=actor.name, order=list(pages))
    merged = merge_actor_checked(pages, resolution, profile_sites=list(pages), image_sites=[])
    fixed = await fix_profile(repo, actor, merged, resolution, pages, await repo.restored_actor_values(actor_id))
    await repo.update_actor(actor_id, mode=WriteMode.AUTO, provider_ids=fixed.provider_ids)


@pytest.mark.parametrize(
    ("page_name", "expected"),
    [("架空甲子", ("5", None)), ("架空別人", (None, None))],
    ids=["site_page_names_the_first", "site_page_names_neither"],
)
@pytest.mark.parametrize("first", [0, 1])
async def test_an_id_without_film_evidence_does_not_depend_on_who_is_computed_first(
    repo: Repository, first: int, page_name: str, expected: tuple[str | None, str | None]
) -> None:
    people = [
        await _claimed_page(
            repo,
            "架空甲子",
            {
                "wikidata": ActorMetadata(name="架空甲子", provider_ids={"wikidata": "Q1", "tmdb": "5"}),
                "tmdb": ActorMetadata(name=page_name, provider_ids={"tmdb": "5"}),
            },
        ),
        await _claimed_page(
            repo,
            "架空乙美",
            {"wikidata": ActorMetadata(name="架空乙美", provider_ids={"wikidata": "Q2", "tmdb": "5"})},
        ),
    ]
    for _ in range(2):
        for actor_id in (people[first], people[1 - first]):
            await _recompute(repo, actor_id)
    found = []
    for actor_id in people:
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        found.append((actor.provider_ids or {}).get("tmdb"))
    assert tuple(found) == expected


@pytest.mark.parametrize("held", [False, True], ids=["new_id", "already_hers"])
@pytest.mark.parametrize("first", [0, 1])
async def test_thin_evidence_wins_over_an_unwritten_page_without_evidence(
    repo: Repository, first: int, held: bool
) -> None:
    """甲只对上一两部片; 乙采用的页面给着同一编号, 但没有作品证据、编号也没写在乙身上: 归甲."""
    pages = [
        ("avbase", ActorMetadata(name="架空甲子", film_numbers=["AAA-001"], provider_ids={"tmdb": "5"}), 1),
        ("wikidata", ActorMetadata(name="架空乙美", provider_ids={"wikidata": "Q2", "tmdb": "5"}), 0),
    ]
    people: list[int] = []
    async with repo._write_session() as session:
        for site, page, common in pages:
            ids = {"tmdb": "5"} if held and common else {}
            actor = Actor(name=str(page.name), raw={site: page.model_dump(mode="json")}, provider_ids=ids)
            session.add(actor)
            await session.commit()
            assert actor.id is not None
            people.append(actor.id)
            session.add(
                ActorIdentityRecord(
                    actor_id=actor.id, site=site, evidence="none", status="accepted", common_films=common
                )
            )
            await session.commit()

    async def recompute(actor_id: int) -> None:
        if actor_id != people[0]:
            await _recompute(repo, actor_id)
            return
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        results = {"avbase": pages[0][1]}
        library = build_film_refs([("AAA-001", [], "2020-01-01")])
        resolution = resolve_site_results(results, library, display_name=actor.name, order=["avbase"])
        found = resolution.assessments["avbase"]
        resolution.assessments["avbase"] = dataclasses.replace(found, detail={**found.detail, "chain_thin": True})
        merged = merge_actor_checked(results, resolution, profile_sites=["avbase"], image_sites=[])
        fixed = await fix_profile(repo, actor, merged, resolution, results, RestoredValues())
        await repo.update_actor(actor_id, mode=WriteMode.AUTO, provider_ids=fixed.provider_ids)

    for actor_id in (people[first], people[1 - first]):
        await recompute(actor_id)

    owners = [await repo.get_actor(actor_id) for actor_id in people]
    assert [(a.provider_ids or {}).get("tmdb") if a else None for a in owners] == ["5", None]


async def test_a_broken_link_value_is_not_an_id(repo: Repository) -> None:
    broken = "https://twitter.com/https://twitter.com/someone"
    assert normalize_id("twitter", broken) is None
    assert normalize_id("instagram", "http:") is None
    assert normalize_id("twitter", "https://twitter.com/someone") == "someone"


@pytest.mark.parametrize(("lister", "kept"), [("stashdb", False), ("wikidata", True)])
async def test_only_the_identity_id_of_someone_elses_page_is_dropped(repo: Repository, lister: str, kept: bool) -> None:
    """被否决的 wiki 页和她核对通过的页面写着同一个推特号: 撤 wikidata 编号, 推特号留着. 她采用着的页面自己就是这个编号时编号也留着."""
    async with repo._write_session() as session:
        mine = Actor(name="架空壬子")
        session.add(mine)
        await session.commit()
    ids = {"wikidata": "Q99", "twitter": "kakuu_x"}
    hers = ActorMetadata(name="架空壬子", birthday="1986-12-11", film_numbers=["AAA-001"])
    pages = {
        "minnano": hers,
        "javstash": hers,
        lister: ActorMetadata(name="架空壬子", film_numbers=["AAA-001"], provider_ids=ids),
        "wikipedia": ActorMetadata(name="架空葉子", birthday="1995-06-15", provider_ids=ids),
    }
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=mine.name, order=list(pages))
    assert resolution.status["wikipedia"] is SiteStatus.FOREIGN
    merged = merge_actor_checked(pages, resolution, profile_sites=list(pages), image_sites=[])
    fixed = await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    assert fixed.provider_ids.get("twitter") == "kakuu_x" and ("wikidata" in fixed.provider_ids) is kept


@pytest.mark.parametrize(("left", "source"), [([], None), (["https://x.test/gf.jpg"], "gfriends")])
async def test_rival_page_avatar_and_link_are_withdrawn_with_records(
    repo: Repository, left: list[str], source: str | None
) -> None:
    """(fork) 合并审核未结、判给对方的共有页: 头像 (合并结果里已没有也一样) 与网址撤下都留修改记录, 理由照实写;
    头像来源记号跟着留下的图走; 来源待审结案写「共有页归对方」."""
    rival, gf = "https://x.test/rival.jpg", "https://x.test/gf.jpg"
    async with repo._write_session() as session:
        mine = Actor(
            name="架空壬子",
            image_urls=[gf, rival],
            source_urls={"javdb": "https://example.test/mixed"},
            field_sources={"image_urls": "javdb"},
        )
        session.add(mine)
        await session.commit()
    assert mine.id is not None
    films = [f"ZZT-0{i:02d}" for i in range(1, 9)]
    pages: dict[str, ActorMetadata | None] = {
        "javdb": ActorMetadata(
            name="架空別人",
            aliases=["架空壬子"],
            film_numbers=films,
            image_urls=[rival],
            source_url="https://example.test/mixed",
        ),
        "avwiki_perfect": ActorMetadata(name="架空壬子", film_numbers=films[1:], source_url="https://example.test/a"),
        "gfriends": ActorMetadata(name="架空壬子", image_urls=[gf]),
    }
    refs = build_film_refs([("ZZT-001", ["t"], "2020-01-01")])
    claims = {"javdb": [PageClaim(7, "架空別人", True, blocks=True)]}
    resolution = resolve_site_results(pages, refs, display_name=mine.name, order=list(pages), page_claims=claims)
    assert resolution.assessments["javdb"].detail.get(RIVAL_PAGE)
    assert resolution.closures["javdb"][1].startswith("共有页归对方")
    merged = merge_actor_checked(pages, resolution, profile_sites=list(pages), image_sites=[])
    merged = merged.model_copy(update={"image_urls": left})  # 选头像之后留下的
    fixed = await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    assert fixed.image_urls == left and "javdb" not in fixed.source_urls
    assert fixed.field_sources.get("image_urls") == source
    async with repo._session() as session:
        rows = (await session.exec(select(ActorCorrection))).all()
    reasons = {(r.kind, r.target): r.reason for r in rows}
    assert reasons[("source_url", "javdb")] == "合并审核未结的共有页归对方, 等审核结案"
    assert ("field", "image_urls") in reasons


@pytest.mark.parametrize(
    ("status", "lacking", "stored", "kept"),
    [
        pytest.param(SiteStatus.FOREIGN, False, "https://a.example/p/1", False, id="判为别人"),
        pytest.param(SiteStatus.UNUSED, False, "https://a.example/p/1", False, id="有反证的不用"),
        pytest.param(SiteStatus.UNUSED, True, "https://a.example/p/1", True, id="依据不够"),
        pytest.param(SiteStatus.HELD, False, "https://a.example/p/1", True, id="待审没有反证"),
        pytest.param(SiteStatus.FOREIGN, False, "https://a.example/p/other", True, id="库里存的是另一页"),
        pytest.param(SiteStatus.FOREIGN, False, None, False, id="库里没有的不新写"),
    ],
)
async def test_stored_link_follows_the_verdict_on_that_page(
    repo: Repository, status: SiteStatus, lacking: bool, stored: str | None, kept: bool
) -> None:
    async with repo._write_session() as session:
        mine = Actor(name="架空庚子", source_urls={"stashdb": stored} if stored else {}, provider_ids={"stashdb": "1"})
        session.add(mine)
        await session.commit()
    page = ActorMetadata(name="別の名", source_url="https://a.example/p/1", provider_ids={"stashdb": "1"})
    resolution = Resolution(status={"stashdb": status}, lacking_sites=frozenset({"stashdb"} if lacking else ()))
    merged = AggregatedActor(source_urls={"stashdb": "https://a.example/p/1"}, provider_ids={"stashdb": "1"})
    fixed = await fix_profile(repo, mine, merged, resolution, {"stashdb": page}, RestoredValues())
    assert fixed.source_urls.get("stashdb") == (stored if kept else None)
    others = status is SiteStatus.FOREIGN or (status is SiteStatus.UNUSED and not lacking)
    assert ("stashdb" in fixed.provider_ids) is not others


@pytest.mark.parametrize(
    ("detail", "disproved"),
    [
        pytest.param({"claim_evidenced": [9]}, True, id="另一位有身份证据"),
        pytest.param({"claim_held": True}, False, id="定不了是谁的"),
        pytest.param({"generic_chain": "甲"}, False, id="通用名链只是认不出"),
    ],
)
async def test_held_page_is_withdrawn_only_with_counter_evidence(
    repo: Repository, detail: dict[str, object], disproved: bool
) -> None:
    async with repo._write_session() as session:
        mine = Actor(name="架空辛子", source_urls={"avbase": "https://a.example/p/1"})
        session.add(mine)
        await session.commit()
    resolution = Resolution(status={"avbase": SiteStatus.HELD})
    resolution.assessments["avbase"] = Assessment(Evidence.NONE, detail=detail)
    fixed = await fix_profile(repo, mine, AggregatedActor(), resolution, {}, RestoredValues())
    assert ("avbase" in fixed.source_urls) is not disproved
    if disproved:  # 之后又写回: 撤销记录作废, 不当成用户还原
        assert mine.id is not None
        await repo.supersede_removals(mine.id, {"avbase": "https://a.example/p/1"}, {})
        async with repo._session() as session:
            [row] = (await session.exec(select(ActorCorrection))).all()
        assert row.reverted_at is not None
        assert (await repo.restored_actor_values(mine.id)).source_urls == set()


async def test_held_page_another_actor_proved_is_withdrawn(repo: Repository) -> None:
    url = "https://wiki.example/x"
    async with repo._write_session() as session:
        other = Actor(name="架空壬子", source_urls={"sougouwiki": url})
        mine = Actor(name="架空癸子", source_urls={"sougouwiki": url})
        session.add_all([other, mine])
        await session.commit()
        assert other.id is not None
        session.add(ActorIdentityRecord(actor_id=other.id, site="sougouwiki", evidence="confirmed", status="accepted"))
        await session.commit()
    resolution = Resolution(status={"sougouwiki": SiteStatus.HELD})
    fixed = await fix_profile(repo, mine, AggregatedActor(), resolution, {}, RestoredValues())
    assert "sougouwiki" not in fixed.source_urls


@pytest.mark.parametrize(("qid", "kept"), [("Q1", False), ("Q2", True)])
async def test_pages_of_the_same_entry_share_the_verdict(repo: Repository, qid: str, kept: bool) -> None:
    async with repo._write_session() as session:
        mine = Actor(name="架空子子", source_urls={"wikidata": "https://d.example/Q"})
        session.add(mine)
        await session.commit()
    pages = {
        "wikipedia": ActorMetadata(name="別名", provider_ids={"wikidata": "Q1"}),
        "wikidata": ActorMetadata(name="別名", source_url="https://d.example/Q", provider_ids={"wikidata": qid}),
    }
    resolution = Resolution(
        status={"wikipedia": SiteStatus.FOREIGN, "wikidata": SiteStatus.UNUSED},
        lacking_sites=frozenset({"wikidata"}),
    )
    fixed = await fix_profile(repo, mine, AggregatedActor(), resolution, pages, RestoredValues())
    assert ("wikidata" in fixed.source_urls) is kept


async def test_supersede_removals_skips_record_reverted_between_read_and_write(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q380) 读到撤销记录之后用户还原了它: 不能再标成「已写回」, 否则这次还原不再受保护."""
    url = "https://a.example/p/1"
    async with repo._write_session() as session:
        mine = Actor(name="架空丑子")
        session.add(mine)
        await session.commit()
        assert mine.id is not None
        session.add(
            ActorCorrection(
                batch_id="b1", actor_id=mine.id, kind="source_url", target="avbase", old_value={"value": url}
            )
        )
        await session.commit()
    write_session = repo._write_session
    reverted: list[int] = []

    @asynccontextmanager
    async def user_reverts_first():
        if not reverted:
            reverted.append(1)
            await repo.revert_actor_corrections("b1")
        async with write_session() as session:
            yield session

    monkeypatch.setattr(repo, "_write_session", user_reverts_first)
    await repo.supersede_removals(mine.id, {"avbase": url}, {})
    async with repo._session() as session:
        [row] = (await session.exec(select(ActorCorrection))).all()
    assert row.reverted_at is not None
    assert "rewritten" not in (row.evidence or {})
    assert (await repo.restored_actor_values(mine.id)).source_urls


async def test_unadopted_tie_is_recorded_and_a_rewritten_removal_stops_counting(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="架空己子", provider_ids={"twitter": "old_one"})
        session.add(actor)
        await session.commit()
    assert actor.id is not None
    merged = AggregatedActor()
    fixed = await fix_profile(repo, actor, merged, Resolution(), {}, RestoredValues(), tied_ids={"twitter"})
    assert "twitter" not in fixed.provider_ids

    async def rows() -> list[ActorCorrection]:
        async with repo._session() as session:
            return list((await session.exec(select(ActorCorrection))).all())

    [row] = await rows()
    assert (row.kind, row.target, row.reverted_at) == ("provider_id", "twitter", None)
    # 以后又写回同一个编号: 那条撤销记录标作废, 不当用户还原过的值
    await fix_profile(
        repo, actor, AggregatedActor(provider_ids={"twitter": "old_one"}), Resolution(), {}, RestoredValues()
    )
    [row] = await rows()
    assert row.reverted_at is not None and (row.evidence or {}).get("rewritten") is True
    assert ("twitter", "old_one") not in (await repo.restored_actor_values(actor.id)).provider_ids


@pytest.mark.parametrize(("backed", "kept"), [(False, False), (True, True)])
async def test_name_only_page_does_not_keep_a_number_that_contradicts_its_link(
    repo: Repository, backed: bool, kept: bool
) -> None:
    url = "https://www.av-league.com/actress/222.html"
    async with repo._write_session() as session:
        actor = Actor(name="架空庚子", provider_ids={"av_league": "111"}, source_urls={"av_league": url})
        session.add(actor)
        await session.commit()
    pages = {
        "avbase": ActorMetadata(name="架空庚子", provider_ids={"av_league": "111"} if backed else {}),
        "av_league": ActorMetadata(name="架空庚子", provider_ids={"av_league": "222"}, source_url=url),
    }
    resolution = Resolution(
        kept=dict(pages),
        assessments={
            "avbase": Assessment(Evidence.CONFIRMED, common=1, listed=1),
            "av_league": Assessment(Evidence.NONE),
        },
        status=dict.fromkeys(pages, SiteStatus.ACCEPTED),
    )
    merged = AggregatedActor(provider_ids={"av_league": "111"}, source_urls={"av_league": url})
    fixed = await fix_profile(repo, actor, merged, resolution, pages, RestoredValues())
    assert ("av_league" in fixed.provider_ids) is kept
    assert fixed.source_urls["av_league"] == url
