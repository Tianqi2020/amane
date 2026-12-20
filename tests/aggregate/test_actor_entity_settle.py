"""同名异人按本片证据定实体 (STSK-143 型) 与短名换全名核实体.

演员库的真实查询 (``actor_entities_with_ambiguity``) 在名字命中几个互不相干的实体时**不给** id (``ids`` 为空、``ambiguous`` 为真);
这里的数据都按这个形状来: 库里先建好实体、别名、演员页快照与身份核对记录, 再走 ``load_actor_identity`` 拿到 ``ActorEntity``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists, settle_by_film_pages
from amane.crawlers.models import FilmActor
from amane.db.models import Actor, ActorAlias, ActorIdentityRecord
from amane.handlers.conflict_rules import load_actor_identity

if TYPE_CHECKING:
    from amane.db.repository import Repository

NUMBER = "TST-143"
OLD, NEW = "旧名甲", "新名乙"
"""``OLD`` 是两个实体共有的别名; ``NEW`` 是实体乙的展示名、同时是实体甲 (重复建档被污染) 的别名: 两个名字都是同名异人."""


async def _seed(repo: Repository) -> tuple[int, int]:
    """实体甲 (展示名「别人丙」): 一个站 (javdb) 的作品列表有本片; 实体乙 (展示名 ``NEW``): 三个资料站的作品列表有本片."""
    async with repo._write_session() as session:
        a = Actor(
            name="别人丙",
            provider_ids={"avbase": "1", "javdb": "x1"},
            raw={
                "javdb": {"name": OLD, "film_numbers": [NUMBER, "TST-001"]},
                "avbase": {"name": "别人丙", "film_numbers": ["TST-142"]},
            },
        )
        b = Actor(
            name=NEW,
            provider_ids={"avbase": "2", "minnano": "m2"},
            raw={
                "avbase": {"name": OLD, "film_numbers": ["tst143"]},
                "avwiki_perfect": {"name": NEW, "film_numbers": [NUMBER]},
                "sougouwiki": {"name": NEW, "film_numbers": [NUMBER]},
                "minnano": {"name": OLD, "film_numbers": []},
            },
        )
        session.add(a)
        session.add(b)
        await session.flush()
        assert a.id is not None and b.id is not None
        session.add(ActorAlias(actor_id=a.id, name=OLD))
        session.add(ActorAlias(actor_id=a.id, name=NEW))
        session.add(ActorAlias(actor_id=b.id, name=OLD))
        for actor_id, site in ((a.id, "javdb"), (a.id, "avbase"), (b.id, "avbase"), (b.id, "avwiki_perfect")):
            session.add(ActorIdentityRecord(actor_id=actor_id, site=site, evidence="confirmed", status="accepted"))
        # 乙的 sougouwiki 页身份核对没通过: 作品列表有本片也不算
        session.add(ActorIdentityRecord(actor_id=b.id, site="sougouwiki", evidence="none", status="held"))
        await session.commit()
        return a.id, b.id


def test_settle_by_film_pages_needs_a_strict_lead() -> None:
    assert settle_by_film_pages({1, 2}, {1: ["javdb"], 2: ["avbase", "avwiki_perfect", "sougouwiki"]}) == {2}
    assert settle_by_film_pages({1, 2}, {2: ["sougouwiki"]}) == {2}
    assert settle_by_film_pages({1, 2}, {1: ["javdb"], 2: ["avbase"]}) is None  # 并列
    assert settle_by_film_pages({1, 2}, {}) is None
    # 同一站点组的两个站只算一组 (演员资料来源与影片来源同站)
    assert settle_by_film_pages({1, 2}, {1: ["sougouwiki", "sougouwiki_film"], 2: ["avbase"]}) is None


def test_duplicate_entities_of_one_person_count_as_one_candidate() -> None:
    """STSK-112 型: 「れおな」是四个实体的展示名 / 别名, 其中两个 (站点 id 一致) 是同一人的重复建档; 只有其中一个的资料站列了本片."""
    pages = {11: ["sougouwiki"]}
    assert settle_by_film_pages({11, 12, 13, 14}, pages, [{11, 12}]) == {11, 12}
    # 两个重复实体各有一个站: 合起来两组, 仍严格多于别人
    assert settle_by_film_pages({1, 2, 3}, {1: ["avbase"], 2: ["sougouwiki"], 3: ["javdb"]}, [{1, 2}]) == {1, 2}


@pytest.mark.asyncio
async def test_real_lookup_gives_no_ids_for_the_shared_names(repo: Repository) -> None:
    """前两轮的测试用了 ``ActorEntity(ids={1, 2}, ambiguous=True)``: 真实查询不会给出这种形状."""
    a, b = await _seed(repo)
    found = await repo.actor_entities_with_ambiguity([OLD, NEW])
    assert found[OLD][0] == frozenset() and found[OLD][2]
    assert found[NEW][0] == frozenset() and found[NEW][2]
    holders = await repo.get_actor_name_holders([OLD, NEW])
    assert holders[OLD] == {a: "别人丙", b: NEW} and holders[NEW] == {a: "别人丙", b: NEW}
    pages = await repo.get_actor_page_film_sites([a, b], NUMBER)
    assert pages == {a: frozenset({"javdb"}), b: frozenset({"avbase", "avwiki_perfect"})}


@pytest.mark.asyncio
async def test_film_pages_settle_the_shared_names_on_one_entity(repo: Repository) -> None:
    a, b = await _seed(repo)
    identity = await load_actor_identity(repo, [OLD, NEW], number=NUMBER)
    for name in (OLD, NEW):
        entity = identity[name]
        assert entity.ids == frozenset({b}) and not entity.ambiguous
        assert entity.candidates == frozenset({a, b})
        assert entity.settled_by == ("avbase", "avwiki_perfect")
        assert entity.display == NEW
    # 没给番号 (审核页重试等): 仍是同名异人, 候选照给
    plain = await load_actor_identity(repo, [OLD])
    assert plain[OLD].ambiguous and plain[OLD].ids == frozenset() and plain[OLD].candidates == frozenset({a, b})


@pytest.mark.asyncio
async def test_merge_writes_the_settled_entity_display_name(repo: Repository) -> None:
    """STSK-143 的演员链只有 javdb (写 ``OLD``) 与 javlibrary (写 ``NEW``); 主选是 javdb. 定出实体乙后名单写乙的展示名,
    落库按展示名精确挂上乙 (写 ``OLD`` 的话两个实体都有这个别名, 落库会另建一个实体)."""
    await _seed(repo)
    identity = await load_actor_identity(repo, [OLD, NEW, "共演甲", "共演乙"], number=NUMBER)
    merged = merge_actor_lists(
        [
            ("javdb", [FilmActor(name="共演甲"), FilmActor(name=OLD), FilmActor(name="共演乙")]),
            ("javlibrary", [FilmActor(name="共演甲"), FilmActor(name="共演乙"), FilmActor(name=NEW)]),
        ],
        identity,
    )
    assert [x.name for x in merged.actors] == ["共演甲", NEW, "共演乙"]
    assert [x.name for x in merged.primary_actors] == ["共演甲", NEW, "共演乙"]
    assert merged.unsettled == []


def test_unsettled_shared_names_with_different_spellings_are_flagged() -> None:
    """本片证据定不出 (候选都没有作品列表列了本片): 名单照旧 (主选写法), 两站写法不同的这一位记 ``unsettled`` 交人指认."""
    shared = ActorEntity(ambiguous=True, candidates=frozenset({1, 2}))
    identity = {OLD: shared, NEW: shared, "共演甲": ActorEntity(ids=frozenset({9}), candidates=frozenset({9}))}
    merged = merge_actor_lists(
        [
            ("javdb", [FilmActor(name="共演甲"), FilmActor(name=OLD)]),
            ("javlibrary", [FilmActor(name="共演甲"), FilmActor(name=NEW)]),
        ],
        identity,
    )
    assert [x.name for x in merged.actors] == ["共演甲", OLD]
    [item] = merged.unsettled
    assert item.name == OLD and item.written == {"javdb": OLD, "javlibrary": NEW}
    assert item.candidates == frozenset({1, 2})


def test_single_spelling_of_a_shared_name_is_not_flagged() -> None:
    """各站写法一样: 只是名字本身是几个实体共有的, 落库按展示名挂, 不记指认待审 (否则全库同名的人都会进待审)."""
    shared = ActorEntity(ambiguous=True, candidates=frozenset({1, 2}))
    merged = merge_actor_lists([("javdb", [FilmActor(name=OLD)]), ("javlibrary", [FilmActor(name=OLD)])], {OLD: shared})
    assert merged.unsettled == []


def test_short_name_widens_only_to_a_full_name_among_its_candidates() -> None:
    """SGA-125 型: 短名「ほのか」是好几个实体的别名 (真实查询: 歧义, 不给 id; 候选里有全名的实体 52). 两个站写全名、实体在候选里才换;
    全名的实体不在短名候选里的 (另一个人), 不换."""
    short, full = "ほのか", "辻井ほのか"
    sources = [
        ("prestige", [FilmActor(name=short)]),
        ("avbase", [FilmActor(name=full)]),
        ("avwiki", [FilmActor(name=full)]),
    ]
    inside = {
        short: ActorEntity(ambiguous=True, candidates=frozenset({52, 60, 61})),
        full: ActorEntity(ids=frozenset({52}), candidates=frozenset({52})),
    }
    assert [a.name for a in merge_actor_lists(sources, inside).actors] == [full]
    # 全名的实体不在短名候选里, 但短名是几个人共用的、写全名的名单里也没有这几个人 (演员库没记全别名): 照样换
    outside = {**inside, full: ActorEntity(ids=frozenset({99}), candidates=frozenset({99}))}
    assert [a.name for a in merge_actor_lists(sources, outside).actors] == [full]
    # 写全名的名单里另列了短名候选里的人 (实体 60): 短名是那个人, 不换成候选以外的「辻井ほのか」
    other = "天然ほのか"
    crowded = [(key, [*actors, FilmActor(name=other)]) for key, actors in sources[1:]]
    with_other = {**outside, other: ActorEntity(ids=frozenset({60}), candidates=frozenset({60}))}
    assert [a.name for a in merge_actor_lists([sources[0], *crowded], with_other).actors] == [other]
    unknown = {full: inside[full]}  # 短名在演员库里完全查不到: 只按「全名以短名结尾」认
    assert [a.name for a in merge_actor_lists(sources, unknown).actors] == [full]


# ---------------------------------------------------------------- 引擎: 名单与指认待审


async def _aggregate(identity: dict[str, ActorEntity]):
    from amane.aggregate import aggregate
    from amane.crawlers.models import SearchQuery
    from tests.aggregate.test_engine import MockCrawler
    from tests.aggregate.test_rescue import NUMBER as FILM
    from tests.aggregate.test_rescue import _film, _priority

    async def lookup(names):  # type: ignore[no-untyped-def]
        return {n: identity[n] for n in names if n in identity}

    crawlers = {
        "javdb": MockCrawler(_film(actors=["共演甲", OLD])),
        "javlibrary": MockCrawler(_film(actors=["共演甲", NEW])),
    }
    return await aggregate(
        SearchQuery(FILM),
        crawlers,
        _priority(["javdb", "javlibrary"]),
        load_actor_identity=lookup,
        costar_record=True,
    )


@pytest.mark.asyncio
async def test_engine_lists_the_settled_display_name_without_a_review() -> None:
    settled = ActorEntity(
        ids=frozenset({2}), candidates=frozenset({1, 2}), settled_by=("avbase", "avwiki_perfect"), display=NEW
    )
    result = await _aggregate({OLD: settled, NEW: settled})
    assert [a.name for a in result.metadata.actors] == ["共演甲", NEW]
    assert not [e for e in result.costars if e["reason"] == "identity_ambiguous"]


@pytest.mark.asyncio
async def test_engine_records_a_pick_review_when_the_entity_stays_unsettled() -> None:
    shared = ActorEntity(ambiguous=True, candidates=frozenset({1, 2}))
    result = await _aggregate({OLD: shared, NEW: shared})
    assert [a.name for a in result.metadata.actors] == ["共演甲", OLD]
    [entry] = [e for e in result.costars if e["name"] == OLD]
    assert entry["status"] == "pending" and entry["reason"] == "identity_ambiguous"
    assert entry["written"] == {"javdb": OLD, "javlibrary": NEW}


def test_pick_review_survives_the_listed_name_filter() -> None:
    """刮削出结果前去掉「名字已在名单里」的待审行; 指认待审 (人就在名单里) 不去掉."""
    from types import SimpleNamespace

    from amane.handlers.scrape import ScrapeHandler

    result = SimpleNamespace(
        metadata=SimpleNamespace(actors=[FilmActor(name=OLD)]),
        costars=[
            {"name": OLD, "status": "pending", "reason": "identity_ambiguous"},
            {"name": OLD, "status": "pending", "reason": "single_source"},
        ],
    )
    ScrapeHandler._drop_listed_costars(result)  # type: ignore[arg-type]
    assert [e["reason"] for e in result.costars] == ["identity_ambiguous"]


# ---------------------------------------------------------------- 同一人的短名与全名同时在名单里 (STSK-112)

SHORT, FULL = "れおな", "冨安れおな"


async def _seed_dup(repo: Repository) -> tuple[int, int, int]:
    """全名实体与短名实体是同一人的重复建档 (minnano / avbase 页面 id 一致); 另一个人的别名也是这个短名."""
    async with repo._write_session() as session:
        full = Actor(
            name=FULL,
            provider_ids={"minnano": "https://example.invalid/actress1.html", "avbase": "45"},
            raw={"sougouwiki": {"name": FULL, "film_numbers": ["TST-112"]}},
        )
        dup = Actor(name=SHORT, provider_ids={"minnano": "https://example.invalid/actress1.html", "avbase": "45"})
        other = Actor(name="別人丁", provider_ids={"minnano": "https://example.invalid/actress2.html"})
        session.add_all([full, dup, other])
        await session.flush()
        assert full.id is not None and dup.id is not None and other.id is not None
        session.add(ActorAlias(actor_id=full.id, name=SHORT))
        session.add(ActorAlias(actor_id=dup.id, name=FULL))
        session.add(ActorAlias(actor_id=other.id, name=SHORT))
        session.add(ActorIdentityRecord(actor_id=full.id, site="sougouwiki", evidence="confirmed", status="accepted"))
        await session.commit()
        return full.id, dup.id, other.id


@pytest.mark.asyncio
async def test_short_name_of_a_duplicated_person_settles_to_the_full_name(repo: Repository) -> None:
    full, dup, other = await _seed_dup(repo)
    assert (await repo.actor_entities_with_ambiguity([SHORT]))[SHORT][2]  # 真实查询: 短名同名多人
    assert sorted(map(sorted, await repo.get_actor_person_groups([full, dup, other]))) == [[full, dup], [other]]
    identity = await load_actor_identity(repo, [SHORT, FULL], number="TST-112")
    assert identity[SHORT].ids == frozenset({full, dup}) and identity[SHORT].display == FULL
    merged = merge_actor_lists(
        [
            ("javlibrary", [FilmActor(name="共演甲"), FilmActor(name=SHORT)]),
            ("avbase", [FilmActor(name="共演甲"), FilmActor(name=SHORT)]),
            ("sougouwiki_film", [FilmActor(name=FULL), FilmActor(name="共演甲")]),
        ],
        identity,
    )
    assert [a.name for a in merged.actors] == ["共演甲", FULL]


def test_unsettled_short_name_collapses_into_the_full_name_of_a_candidate() -> None:
    """本片证据定不出短名是谁, 但名单里同时有短名与候选实体之一的全名、没有任何来源把两人列在一起: 是同一人, 只留全名 (放在靠前的位置)."""
    from amane.aggregate.actor_merge import collapse_short_duplicates

    identity = {
        SHORT: ActorEntity(ambiguous=True, candidates=frozenset({1, 2, 3})),
        FULL: ActorEntity(ids=frozenset({1, 2}), candidates=frozenset({1, 2})),
    }
    sources = [("javlibrary", [FilmActor(name=SHORT)]), ("sougouwiki_film", [FilmActor(name=FULL)])]
    out, dropped = collapse_short_duplicates(
        [FilmActor(name="共演甲"), FilmActor(name=SHORT), FilmActor(name="共演乙"), FilmActor(name=FULL)],
        sources,
        identity,
    )
    assert [a.name for a in out] == ["共演甲", FULL, "共演乙"] and dropped == {SHORT: FULL}
    # 有来源把两人列在同一份名单里: 是两个人, 不动
    together = [*sources, ("javdb", [FilmActor(name=SHORT), FilmActor(name=FULL)])]
    kept, none = collapse_short_duplicates([FilmActor(name=SHORT), FilmActor(name=FULL)], together, identity)
    assert [a.name for a in kept] == [SHORT, FULL] and none == {}
    # 全名的实体不在短名候选里 (另一个人): 不动
    stranger = {**identity, FULL: ActorEntity(ids=frozenset({9}), candidates=frozenset({9}))}
    kept, none = collapse_short_duplicates([FilmActor(name=SHORT), FilmActor(name=FULL)], sources, stranger)
    assert none == {}


def test_unsettled_shared_full_name_collapses_into_the_unique_one() -> None:
    """SBNS-012 型: 「白坂ゆり」是实体 1 的展示名、又是实体 2 (展示名「白坂百合」) 的别名, 本片证据定不出; DMM 写「白坂百合」, 别的站写「白坂ゆり」,
    没有一份名单两个都列: 是同一人, 只留认得出唯一实体的「白坂百合」."""
    from amane.aggregate.actor_merge import collapse_short_duplicates

    shared, unique = "白坂ゆり", "白坂百合"
    identity = {
        shared: ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
        unique: ActorEntity(ids=frozenset({2}), candidates=frozenset({2})),
    }
    sources = [("javdb", [FilmActor(name=shared)]), ("dmm", [FilmActor(name=unique)])]
    out, dropped = collapse_short_duplicates([FilmActor(name=shared), FilmActor(name=unique)], sources, identity)
    assert [a.name for a in out] == [unique] and dropped == {shared: unique}


def test_sbns_012_shape_through_the_merge() -> None:
    """DMM 写「白坂百合」(主选), 三个站写「白坂ゆり」(同名异人, 定不下), 两个实体都没有本片证据: 不挂到 DMM 写法的实体上,
    名单写独立组最多的「白坂ゆり」一次, 记指认待审 (用户 12-19: 进 identity_ambiguous 待审, 不自动挂人)."""
    shared, unique = "白坂ゆり", "白坂百合"
    identity = {
        shared: ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
        unique: ActorEntity(ids=frozenset({2}), candidates=frozenset({2})),
        "共演甲": ActorEntity(ids=frozenset({5}), candidates=frozenset({5})),
    }
    merged = merge_actor_lists(
        [
            ("dmm", [FilmActor(name="共演甲"), FilmActor(name=unique)]),
            ("javdb", [FilmActor(name=shared), FilmActor(name="共演甲")]),
            ("javlibrary", [FilmActor(name="共演甲"), FilmActor(name=shared)]),
            ("nagae", [FilmActor(name="共演甲"), FilmActor(name=shared)]),
        ],
        identity,
    )
    assert [a.name for a in merged.actors] == ["共演甲", shared]
    assert [u.name for u in merged.unsettled] == [shared]


def test_short_name_widens_when_the_full_name_entity_lists_the_film() -> None:
    """SGA-144 型: 短名「ゆら」只对应一个没有作品资料的同名实体 (另一个人), 两个站写「最上ゆら」, 其实体的资料站作品列表列了本片: 换全名."""
    short, full = "ゆら", "最上ゆら"
    sources = [
        ("prestige", [FilmActor(name=short)]),
        ("avbase", [FilmActor(name=full)]),
        ("avwiki", [FilmActor(name=full)]),
    ]
    identity = {
        short: ActorEntity(ids=frozenset({3}), candidates=frozenset({3})),
        full: ActorEntity(ids=frozenset({7}), candidates=frozenset({7}), film_pages=("sougouwiki",)),
    }
    assert [a.name for a in merge_actor_lists(sources, identity).actors] == [full]
    no_pages = {**identity, full: ActorEntity(ids=frozenset({7}), candidates=frozenset({7}))}
    assert [a.name for a in merge_actor_lists(sources, no_pages).actors] == [short]


@pytest.mark.asyncio
async def test_official_cast_addition_collapses_the_shared_spelling() -> None:
    """SBNS-012 型 (走引擎): 主选 (片商站) 与两个站写「白坂ゆり」(同名异人, 定不下), DMM 官方出演者栏写「白坂百合」.
    「白坂百合」是同一位置的另一种写法、对应的实体定不下 (指认待审): 官方名单对账不补它, 名单只留「白坂ゆり」, 记指认待审行."""
    from amane.aggregate import aggregate
    from amane.crawlers.models import SearchQuery
    from tests.aggregate.test_engine import MockCrawler
    from tests.aggregate.test_rescue import NUMBER as FILM
    from tests.aggregate.test_rescue import _film, _priority

    shared, unique = "白坂ゆり", "白坂百合"
    identity = {
        shared: ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
        unique: ActorEntity(ids=frozenset({2}), candidates=frozenset({2})),
        "共演甲": ActorEntity(ids=frozenset({5}), candidates=frozenset({5})),
    }

    async def lookup(names):  # type: ignore[no-untyped-def]
        return {n: identity[n] for n in names if n in identity}

    crawlers = {
        "javdb": MockCrawler(_film(actors=["共演甲", shared])),
        "javlibrary": MockCrawler(_film(actors=[shared, "共演甲"])),
        "dmm": MockCrawler(_film(actors=["共演甲", unique])),
    }
    result = await aggregate(
        SearchQuery(FILM),
        crawlers,
        _priority(["javdb", "javlibrary", "dmm"]),
        load_actor_identity=lookup,
        official_cast_min_groups=2,
    )
    assert [a.name for a in result.metadata.actors] == ["共演甲", shared]
    assert any(c["name"] == shared and c["reason"] == "identity_ambiguous" for c in result.costars)
