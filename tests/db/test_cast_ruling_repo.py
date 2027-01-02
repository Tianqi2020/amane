"""(fork) 出演名单收尾裁定用到的仓库查询与结案行的保留. 名字、番号全是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlmodel import select

from amane.aggregate.cast_ruling import PagePerson
from amane.crawlers.parsing import fold_number
from amane.db.models import (
    Actor,
    ActorIdentityRecord,
    ActorSiteId,
    CostarStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
)
from amane.handlers.conflict_rules import load_actor_identity
from amane.handlers.rule_targets import MOVIE_TARGETS

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _record(actor_id: int, site: str, evidence: str, matched: tuple[str, ...] = ()) -> ActorIdentityRecord:
    detail = {"matched_numbers": [fold_number(n) for n in matched]}
    return ActorIdentityRecord(
        actor_id=actor_id, site=site, evidence=evidence, status="accepted", common_films=len(matched), detail=detail
    )


async def _actor(repo: Repository, name: str, films: dict[str, list[str]], **snap: object) -> int:
    async with repo._write_session() as session:
        raw = {site: {"name": name, "film_numbers": numbers, **snap} for site, numbers in films.items()}
        actor = Actor(name=name, raw=raw)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(
            ActorIdentityRecord(actor_id=actor.id, site=site, evidence="confirmed", status="accepted") for site in films
        )
        await session.commit()
        return actor.id


@pytest.mark.asyncio
async def test_film_page_people_need_the_exact_number(repo: Repository) -> None:
    """``XQ-061`` 不能对上 ``24XQ-061``: 页面没给发行日和片名."""
    await _actor(repo, "山川三奈", {"javdb": ["XQ-061"]})
    await _actor(repo, "海野二葉", {"javdb": ["24XQ-061"]})
    assert [n for n, *_ in await repo.get_film_page_people("24XQ-061")] == ["海野二葉"]
    # 索引建好之后新增的演员也查得到
    await _actor(repo, "青空一花", {"javdb": ["24XQ-061"]})
    assert len(await repo.get_film_page_people("24XQ-061")) == 2


@pytest.mark.asyncio
async def test_dropped_digits_count_with_same_day_and_title_and_early_films_are_flagged(repo: Repository) -> None:
    await repo.upsert_metadata(number="24XQ-019", release="2016-11-25", title="青い空の下で二人きり")
    await _actor(repo, "山川三奈", {"javdb": ["XQ-019"]}, film_dates={"青い空の下で二人きり": "2016-11-25"})
    await _actor(repo, "海野二葉", {"javdb": ["24XQ-019"]}, films_oldest="2025-05-22")
    found = {row[0]: row[3] for row in await repo.get_film_page_people("24XQ-019")}
    assert found == {"山川三奈": False, "海野二葉": True}


@pytest.mark.asyncio
async def test_official_person_id_picks_one_of_the_namesakes(repo: Repository) -> None:
    first = await _actor(repo, "青空一花", {})
    await _actor(repo, "海野二葉", {})
    async with repo._write_session() as session:
        session.add(ActorSiteId(actor_id=first, site="dmm", site_person_id="900001", name="はな"))
        await session.commit()
    await repo.upsert_metadata(
        number="XQ-200", raw={"r18dev:jp": {"actors": [{"name": "はな", "source_person_id": "900001"}]}}
    )
    assert await repo.get_film_official_actor_ids("XQ-200", ["はな", "そら"]) == {"はな": first}


@pytest.mark.asyncio
async def test_closed_row_stays_closed_until_its_sources_change(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="XQ-300")
    assert meta.id is not None
    entry = {"name": "山川三奈", "reason": "single_source", "sources": ["javdb"], "groups": ["javdb"], "written": {}}
    await repo.replace_costar_records(meta.id, [{**entry, "status": "withdrawn"}])
    await repo.replace_costar_records(meta.id, [{**entry, "status": "pending"}])
    assert [r.status for r in await repo.list_costar_records(meta.id)] == [CostarStatus.WITHDRAWN]
    await repo.replace_costar_records(meta.id, [{**entry, "status": "pending", "sources": ["javdb", "avbase"]}])
    assert [r.status for r in await repo.list_costar_records(meta.id)] == [CostarStatus.PENDING]


@pytest.mark.asyncio
async def test_films_waiting_for_a_cast_list(repo: Repository) -> None:
    """只挑因为没拿到名单而定不下、快照里也没有该站名单的片."""
    cases: list[tuple[str, str, dict[str, dict[str, object]]]] = [
        ("XQ-101", "mirror_unchecked", {}),
        ("XQ-102", "identity_ambiguous", {"sougouwiki_film": {"actors": [{"name": "山川三奈"}]}}),
        ("XQ-103", "identity_ambiguous", {"sougouwiki_film": {"actors": []}}),
        ("XQ-104", "single_source", {}),
    ]
    for number, reason, raw in cases:
        meta = await repo.upsert_metadata(number=number, raw=raw)
        assert meta.id is not None
        entry = {"name": "海野二葉", "status": "pending", "reason": reason, "sources": [], "groups": [], "written": {}}
        await repo.replace_costar_records(meta.id, [entry])
    found = await repo.films_waiting_for_cast_list("sougouwiki_film")
    assert [number for number, *_ in found] == ["XQ-101", "XQ-103"]


@pytest.mark.asyncio
async def test_costar_mentions_on_a_page_that_lists_the_film(repo: Repository) -> None:
    await _actor(repo, "青空一花", {"sougouwiki": ["XQ-201"]}, film_costars={"XQ-201": ["山川三奈"]})
    found = await repo.get_film_page_people("XQ-201")
    assert [row[0] for row in found] == ["青空一花", "山川三奈"]
    mention = found[1]
    assert mention[1] == () and mention[4] == "青空一花"


async def _page_added(repo: Repository, number: str, name: str, **film: Any) -> None:
    meta = await repo.upsert_metadata(number=number, actors=[name], **film)
    assert meta.id is not None
    entry = {
        "name": name,
        "status": "adopted",
        "reason": "actor_pages",
        "sources": ["javdb"],
        "groups": [],
        "written": {},
    }
    await repo.replace_costar_records(meta.id, [entry])


@pytest.mark.asyncio
async def test_page_confirmation_does_not_count_films_she_got_through_pages(repo: Repository) -> None:
    """只凭资料页补进来的片不能反过来证实那一页: 本片与另一部都是这样补的就不算核过; 有别的作品佐证才算."""
    actor_id = await _actor(repo, "山川三奈", {})
    numbers = ["XQ-401", "XQ-402"]
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        sites = ("javdb", "avbase", "avwiki", "sougouwiki")
        actor.raw = {site: {"name": "山川三奈", "film_numbers": numbers} for site in sites}
        session.add(actor)
        session.add_all(
            [
                _record(actor_id, "javdb", "confirmed", ("XQ-401", "XQ-402")),
                _record(actor_id, "avbase", "confirmed", ("XQ-401", "XQ-900")),
                _record(actor_id, "avwiki", "confirmed"),
                _record(actor_id, "sougouwiki", "none"),
            ]
        )
        await session.commit()
    for number in numbers:
        await _page_added(repo, number, "山川三奈")
    [row] = await repo.get_film_page_people("XQ-401")
    assert row[1] == ("avbase", "avwiki", "javdb", "sougouwiki")
    assert row[5] == ("avbase", "avwiki")
    # 身份判定的作品重合也不数这些片
    await repo.upsert_metadata(number="XQ-900", actors=["山川三奈"])
    refs = await repo.get_actor_film_refs(actor_id)
    assert refs.numbers == {fold_number("XQ-900")}


@pytest.mark.asyncio
async def test_actor_known_only_through_pages_has_no_films_but_is_not_a_stranger(repo: Repository) -> None:
    actor_id = await _actor(repo, "海野二葉", {})
    await _page_added(repo, "XQ-500", "海野二葉")
    refs = await repo.get_actor_film_refs(actor_id)
    assert not refs.numbers and not refs.shared_only


@pytest.mark.asyncio
async def test_page_entry_costars_and_era_gap(repo: Repository) -> None:
    await repo.upsert_metadata(number="XQ-600", release="2024-04-25")
    actor_id = await _actor(repo, "青空一花", {"sougouwiki": ["XQ-600"]}, film_costars={"XQ-600": ["山川三奈"]})
    await repo.upsert_metadata(number="XQ-601", release="2008-01-07", actors=["青空一花"])
    row = (await repo.get_film_page_people("XQ-600"))[0]
    assert row[6] == ("山川三奈",) and row[7] == 16
    await repo.upsert_metadata(number="XQ-602", release="2020-05-01", actors=["青空一花"])
    assert (await repo.get_film_page_people("XQ-600"))[0][7] == 0
    assert actor_id


@pytest.mark.asyncio
async def test_birthdays_reach_the_ruling(repo: Repository) -> None:
    await repo.upsert_metadata(number="XQ-700", release="2024-04-25", actors=["水谷あおい"])
    await _actor(repo, "枢木あおい", {"sougouwiki": ["XQ-700"]})
    async with repo._write_session() as session:
        for actor in (await session.exec(select(Actor))).all():
            actor.birthday = "1995-01-02" if actor.name == "枢木あおい" else "1998-03-04"
            session.add(actor)
        await session.commit()
    [row] = await repo.get_film_page_people("XQ-700")
    assert PagePerson(*row).birthday == "1995-01-02"
    identity = await load_actor_identity(repo, ["水谷あおい"], number="XQ-700")
    assert identity["水谷あおい"].birthday == "1998-03-04"


@pytest.mark.asyncio
async def test_page_entry_with_the_same_day_and_title_is_this_work(repo: Repository) -> None:
    await repo.upsert_metadata(number="XQ-800", title="架空の物語 その一", release="2024-04-25")
    await _actor(repo, "山川三奈", {"javdb": ["XQ-800"]}, film_dates={"架空の物語 その一": "2024-04-25"})
    await _actor(repo, "森野四葉", {"javdb": ["XQ-800"]}, film_dates={"架空の物語 その一": "2019-01-01"})
    rows = {row[0]: PagePerson(*row).same_work for row in await repo.get_film_page_people("XQ-800")}
    assert rows == {"山川三奈": True, "森野四葉": False}


@pytest.mark.asyncio
async def test_a_page_entry_for_another_film_with_the_same_number_is_neither_evidence_nor_counter(
    repo: Repository,
) -> None:
    """(fork) 别家用过同一个番号: 条目日期差 200 天以上、片名也对不上的不算; 同片名、缺日期的照旧."""
    meta = await repo.upsert_metadata(number="XQ-700", release="2024-03-29", title="従順な新人の育て方 06")
    assert meta.id is not None
    cases = {
        "山川三奈": "2015-07-17 ぜんぜん別の作品の題名",
        "海野二葉": "2015-07-17 従順な新人の育て方 06",
        "青空一花": " ぜんぜん別の作品の題名",
    }
    for name, entry in cases.items():
        await _actor(repo, name, {"sougouwiki": ["XQ-700"]}, film_entries={"XQ-700": entry})

    rows = await repo.get_film_page_people("XQ-700")
    assert [row[0] for row in rows if not row[10]] == ["海野二葉", "青空一花"]
    assert await repo.films_with_other_film_entries() == {meta.id}
    [other] = await repo.get_actors_by_names(["山川三奈"])
    assert other.id is not None
    assert await repo.films_with_other_film_entries(other.id) == set()  # 不是凭资料页补进去的
    await _page_added(repo, "XQ-700", "山川三奈", release="2024-03-29", title="従順な新人の育て方 06")
    assert await repo.films_with_other_film_entries(other.id) == {meta.id}


@pytest.mark.asyncio
async def test_only_page_added_actors_with_undated_pages_are_reread(repo: Repository) -> None:
    undated = await _actor(repo, "山川三奈", {"sougouwiki": ["XQ-710"]})
    await _actor(repo, "海野二葉", {"sougouwiki": ["XQ-711"]}, film_entries={"XQ-711": "2020-01-01 題名"})
    unused = await _actor(repo, "青空一花", {"sougouwiki": ["XQ-712"]})
    await _page_added(repo, "XQ-710", "山川三奈")
    await _page_added(repo, "XQ-711", "海野二葉")

    assert await repo.actors_with_undated_film_pages() == {undated: ["sougouwiki"]}
    assert await repo.actors_with_undated_film_pages([unused]) == {}


@pytest.mark.asyncio
async def test_another_film_entry_people_and_open_costar_queries(repo: Repository) -> None:
    """(fork) 另一部片条目里的人 (含同条目出演者) 单独带出; 规则重跑挑片挑人的查询."""
    meta = await repo.upsert_metadata(
        number="XQ-900", title="架空の物語 その二", release="2024-03-29", actors=["青空一花"]
    )
    assert meta.id is not None
    costars = {"XQ-900": ["森野四葉", "甲野花子　妻：乙川桜"]}
    owner = await _actor(
        repo,
        "山川三奈",
        {"sougouwiki": ["XQ-900"]},
        film_entries={"XQ-900": "2015-07-17 ぜんぜん別の作品の題名"},
        film_costars=costars,
    )
    rows = await repo.get_film_page_people("XQ-900")
    assert {row[0] for row in rows if row[10]} == {"山川三奈", "森野四葉", "甲野花子", "乙川桜"}  # 角色标签读出时拆开
    assert await repo.actors_with_outdated_own_rows([owner]) == {owner}
    assert await repo.open_costar_film_ids() == set()
    assert await repo.films_with_unasked_pending_costars() == []
    entry = {
        "name": "森野四葉",
        "status": "pending",
        "reason": "single_source",
        "sources": ["javbus"],
        "groups": [],
        "written": {},
    }
    await repo.replace_costar_records(meta.id, [entry])
    assert await repo.open_costar_film_ids() == {meta.id}
    [(number, _, _, sites)] = await repo.films_with_unasked_pending_costars()
    assert number == "XQ-900" and "avbase" in sites


@pytest.mark.asyncio
async def test_dated_wiki_entry_proves_this_film_for_the_owner_and_her_costars(repo: Repository) -> None:
    """(fork) 素人百科页本番号条目与本片日期相近、片名对得上: 就是本片, 她写的共演者同样算."""
    await repo.upsert_metadata(number="XQ-901", title="【限定】架空の物語 その三の長い題名", release="2024-03-29")
    await _actor(
        repo,
        "山川三奈",
        {"sougouwiki": ["XQ-901"]},
        film_entries={"XQ-901": "2024-03-29 架空の物語 その三の長い題名"},
        film_costars={"XQ-901": ["森野四葉"]},
    )
    rows = {row[0]: PagePerson(*row) for row in await repo.get_film_page_people("XQ-901")}
    assert rows["山川三奈"].same_work and rows["森野四葉"].same_work


@pytest.mark.asyncio
async def test_unread_avwiki_page_is_flagged_and_queued_for_rereading(repo: Repository) -> None:
    await repo.upsert_metadata(number="XQ-902", title="架空の物語 その四", release="2024-03-29")
    actor = await _actor(repo, "山川三奈", {"avwiki_perfect": ["XQ-902"]})
    await _actor(repo, "海野二葉", {"avwiki_perfect": ["XQ-902"]}, film_costars_read=True)
    rows = {row[0]: PagePerson(*row) for row in await repo.get_film_page_people("XQ-902")}
    assert rows["山川三奈"].unread == ("avwiki_perfect",) and rows["海野二葉"].unread == ()
    assert await repo.actors_with_unread_film_pages("XQ-902") == {actor: ["avwiki_perfect"]}


@pytest.mark.asyncio
async def test_unread_page_used_by_an_open_costar_row_is_outdated(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="XQ-903", actors=["青空一花"])
    assert meta.id is not None
    actor = await _actor(repo, "山川三奈", {"avwiki_perfect": ["XQ-903"]})
    assert await repo.actors_with_outdated_own_rows([actor]) == set()
    entry = {
        "name": "山川三奈",
        "status": "pending",
        "reason": "single_source",
        "sources": ["avwiki_perfect"],
        "groups": [],
        "written": {},
    }
    await repo.replace_costar_records(meta.id, [entry])
    assert await repo.actors_with_outdated_own_rows([actor]) == {actor}


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["javdb", "avbase"])
async def test_javdb_and_avbase_entries_give_dates_and_never_count_as_another_film(repo: Repository, site: str) -> None:
    """(fork) 条目日期交给裁定去对; 对不上的不当另一部片, 仍是候选."""
    meta = await repo.upsert_metadata(number="XQ-720", release="2024-03-29", title="従順な新人の育て方 06")
    assert meta.id is not None
    entries = {
        "山川三奈": "2015-07-17 ぜんぜん別の作品の題名",
        "海野二葉": "2024-03-29 従順な新人の育て方 06",
    }
    for name, entry in entries.items():
        await _actor(repo, name, {site: ["XQ-720"]}, film_entries={"XQ-720": entry})
    await _actor(repo, "青空一花", {site: ["XQ-720"]})

    rows = {row[0]: PagePerson(*row) for row in await repo.get_film_page_people("XQ-720")}
    assert not rows["山川三奈"].elsewhere and rows["山川三奈"].sites == (site,)
    assert rows["山川三奈"].dates == ("2015-07-17",)
    assert rows["海野二葉"].same_work and rows["海野二葉"].dates == ("2024-03-29",)
    assert rows["青空一花"].dates == ()


@pytest.mark.asyncio
async def test_her_other_works_studio_spellings_and_shared_ids_are_reported(repo: Repository) -> None:
    await repo.upsert_metadata(number="XQ-740", release="2010-04-07")
    hers = await _actor(repo, "山川三奈", {"javdb": ["XQ-740"]})
    other = await _actor(repo, "海野二葉", {})
    for number, release in (("XQ-741", "2009-09-07"), ("XQ-742", "2012-05-07")):
        await repo.upsert_metadata(number=number, release=release, studio="Kakuu", actors=["山川三奈"])
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.STUDIO, source_name="架空堂", action=FacetRuleAction.ALIAS, target_name="Kakuu")
        )
        for actor_id, name in ((hers, "山川三奈"), (other, "海野二葉")):
            session.add(ActorSiteId(actor_id=actor_id, site="dmm", site_person_id="900001", name=name))
        await session.commit()

    [row] = await repo.get_film_page_people("XQ-740")
    person = PagePerson(*row)
    assert (person.works_from, person.works_to) == ("2009-09-07", "2012-05-07")
    assert set(person.studios) == {"Kakuu", "架空堂"}
    assert person.kin == ("海野二葉",)


@pytest.mark.asyncio
async def test_numbers_only_additions_are_reread_and_recomputed(repo: Repository) -> None:
    bare = await _actor(repo, "山川三奈", {"javdb": ["XQ-730"]})
    dated = await _actor(repo, "海野二葉", {"javdb": ["XQ-731"]}, film_entries={"XQ-731": "2020-01-01 題名"})
    await _page_added(repo, "XQ-730", "山川三奈")
    await _page_added(repo, "XQ-731", "海野二葉")
    assert await repo.actors_with_numbers_only_additions([bare, dated], ("javdb", "avbase")) == {bare}
    assert await repo.actors_with_numbers_only_additions([bare], ("avbase",)) == set()
    metas = [await repo.get_metadata_by_number(n) for n in ("XQ-730", "XQ-731")]
    assert await repo.films_added_by_pages() == {m.id for m in metas if m is not None}


@pytest.mark.asyncio
async def test_kept_but_unmatched_person_still_counts_as_added_by_her_page(repo: Repository) -> None:
    """(fork) 没自动撤下、在等人定的, 下次刮削仍认得她是资料页补进名单的."""
    await _actor(repo, "山川三奈", {"javdb": ["XQ-750"]})
    meta = await repo.upsert_metadata(number="XQ-750", actors=["山川三奈"])
    assert meta.id is not None
    entry = {
        "name": "山川三奈",
        "status": "pending",
        "reason": "page_unmatched_listed",
        "sources": ["javdb"],
        "groups": [],
        "written": {},
        "basis": "演员页条目日期 没有",
    }
    await repo.replace_costar_records(meta.id, [entry])
    [row] = await repo.get_film_page_people("XQ-750")
    assert PagePerson(*row).listed
    assert await repo.page_added_costar_names(meta.id) == ["山川三奈"]
    [record] = await repo.list_costar_records(meta.id)
    assert record.basis == "演员页条目日期 没有"


@pytest.mark.asyncio
async def test_noted_page_costars_are_read_as_single_people(repo: Repository) -> None:
    """(Q310) 演员快照里早先解析写下的说明文字与连写, 读出来时清洗; 挑选范围只含已经记下这类待审行的片."""
    meta = await repo.upsert_metadata(number="XQ-950")
    other = await repo.upsert_metadata(number="XQ-951")
    assert meta.id is not None and other.id is not None
    await _actor(repo, "青空一花", {"sougouwiki": ["XQ-950"]}, film_costars={"XQ-950": ["山川三奈・森野四葉　出演順"]})
    rows = await repo.get_film_page_people("XQ-950")
    assert [row[0] for row in rows] == ["青空一花", "山川三奈", "森野四葉"]
    entry = {"status": "pending", "reason": "single_source", "sources": ["sougouwiki"], "groups": [], "written": {}}
    await repo.replace_costar_records(meta.id, [{**entry, "name": "山川三奈　出演順"}])
    await repo.replace_costar_records(other.id, [{**entry, "name": "森野四葉"}])
    assert await repo.films_with_noted_page_costars() == {meta.id}


@pytest.mark.asyncio
async def test_page_seat_rule_picks_only_films_a_page_would_add_someone_to(repo: Repository) -> None:
    """``cast-page-same-seat`` 的挑片 (NCYF-001 这类): 名单上的人资料页列了本片, 另有名单外的人只有一个站的页面列了."""
    picked = await repo.upsert_metadata(number="XQ-400", actors=["青空一花"])
    await repo.upsert_metadata(number="XQ-401", actors=["青空一花"])
    await repo.upsert_metadata(number="XQ-402", actors=["青空一花", "山川三奈"])
    async with repo._write_session() as session:
        for name, site, numbers in (
            ("青空一花", "sougouwiki", ["XQ-400", "XQ-401", "XQ-402"]),
            ("山川三奈", "javdb", ["XQ-400", "XQ-402"]),
        ):
            actor = (await session.exec(select(Actor).where(Actor.name == name))).one()
            actor.raw = {site: {"name": name, "film_numbers": numbers}}
            session.add(actor)
        await session.commit()
    assert await MOVIE_TARGETS["cast-page-same-seat"](repo, cast("Any", None), None) == {picked.id}
