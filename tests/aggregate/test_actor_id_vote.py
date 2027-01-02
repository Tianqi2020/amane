"""(fork) 外部编号写回按独立来源组计票."""

import pytest

from amane.aggregate.actor import AggregatedActor, merge_actor_metadata, merge_actor_scrape_result
from amane.aggregate.actor_id_vote import (
    is_foreign_page,
    pick_provider_id,
    settle_provider_ids,
    stored_form,
    tie_unadopted,
)
from amane.aggregate.actor_withdraw import plan_withdrawal
from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetKind
from amane.db.repository import Repository
from amane.enums import SiteName
from amane.handlers import rule_targets

_URL = "https://x.com/aya8tachibana"


@pytest.mark.parametrize(
    ("key", "claims", "stored", "expected"),
    [
        # 两个来源组给同一值, 一组给另一值: 多的胜, 库里原串不改
        ("instagram", {"wikipedia": "new_one", "javstash": "https://www.instagram.com/old", "minnano": "old"}, "old", "old"),
        # javstash 与 stashdb 互抄, 只算一票: 与另一组平票, 保留现值
        ("twitter", {"wikipedia": "kept", "javstash": "other", "stashdb": "other"}, "kept", "kept"),
        # 1:1 平票保留现值
        ("twitter", {"wikipedia": "mizuki_an", "javstash": _URL}, _URL, _URL),
        # wikipedia / wikidata 同一组, 只算一票
        ("twitter", {"wikipedia": "mizuki_an", "wikidata": "mizuki_an", "javstash": _URL}, _URL, _URL),
        # 同一编号不同写法: 保留库里原来的字符串
        ("twitter", {"javstash": "https://x.com/Ninolili_"}, "ninolili_", "ninolili_"),
        # iafd 整条网址与旧式 slug 平票: 保留网址
        ("iafd", {"wikidata": "nozomihazuki", "stashdb": "https://www.iafd.com/person.rme/id=a"},
         "https://www.iafd.com/person.rme/id=a", "https://www.iafd.com/person.rme/id=a"),
        # 库里没有: 存裸编号, 大小写照原样
        ("twitter", {"javstash": "https://x.com/Shizuka_NAX?s=1"}, None, "Shizuka_NAX"),
        # 库里值得票少: 换成多数
        ("imdb", {"javstash": "nm2", "wikidata": "nm2"}, "nm1", "nm2"),
        # 平票且库里值没有页面给: 仍保留库里现值
        ("twitter", {"wikipedia": "a", "javstash": "b"}, "c", "c"),
        ("gfriends", {"gfriends": "甲野花子"}, None, None),
    ],
)  # fmt: skip
def test_pick_provider_id(key: str, claims: dict[str, str], stored: str | None, expected: str | None) -> None:
    assert pick_provider_id(key, claims, stored) == expected


def test_stored_form_keeps_project_formats() -> None:
    assert stored_form("wikidata", "https://www.wikidata.org/wiki/Q123") == "Q123"
    url = "https://www.minnano-av.com/actress1.html"
    assert stored_form("minnano", url) == url


def test_settle_after_merge() -> None:
    results = {
        SiteName.WIKIPEDIA: ActorMetadata(name="甲", provider_ids={"twitter": "other", "gfriends": "甲"}),
        SiteName.JAVSTASH: ActorMetadata(name="甲", provider_ids={"twitter": _URL, "tmdb": "5"}),
    }
    sites = [SiteName.WIKIPEDIA, SiteName.JAVSTASH]
    fetched = merge_actor_metadata(results, profile_sites=sites, image_sites=[])
    current = AggregatedActor(provider_ids={"twitter": "aya8tachibana", "javdb": "Ab1"})
    merged = settle_provider_ids(merge_actor_scrape_result(fetched, current), fetched, current)
    assert merged.provider_ids == {"twitter": "aya8tachibana", "gfriends": "甲", "tmdb": "5", "javdb": "Ab1"}


def test_name_only_pages_back_the_stored_value() -> None:
    """只凭名字采用的页不写编号, 但现值仍由它们给出时算它们的票."""
    key, stored = "wikidata", "Q100"
    claims = {"wikipedia": "Q200"}
    name_only = {"javstash": stored, "stashdb": stored}
    assert pick_provider_id(key, claims, stored) == "Q200"
    # 现值只靠名字页撑着, 与另一来源组打平: 不采用 (用户 12-30)
    assert tie_unadopted(key, claims, stored, {**claims, **name_only})
    assert pick_provider_id(key, claims, stored, {**claims, **name_only}) is None
    # 名字页给的别的值不算数, 现值没有任何采用页给出时照换
    assert pick_provider_id(key, claims, stored, {**claims, "javstash": "Q300"}) == "Q200"


def test_name_only_page_gives_no_vote_when_its_group_claimed_another_value() -> None:
    """同一来源组核对通过的页给了别的值时, 该组的名字页不再给现值记票."""
    claims = {"wikipedia": "Q1"}
    assert pick_provider_id("wikidata", claims, "Q2", {**claims, "wikidata": "Q2"}) == "Q1"


@pytest.mark.asyncio(loop_scope="function")
async def test_split_page_id_targets(repo: Repository) -> None:
    await repo.upsert_metadata(number="ID-1", actors=["山田花子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    rule = ["actor-id-vote"]
    actor.provider_ids = {"twitter": "aya8tachibana"}
    actor.raw = {"javstash": {"provider_ids": {"twitter": _URL}}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == []
    actor.raw = {**actor.raw, "wikipedia": {"provider_ids": {"twitter": "mizuki_an"}}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == [actor.id]


def test_ids_written_without_a_vote_use_the_stored_form() -> None:
    merged = AggregatedActor(provider_ids={"wikidata": "https://www.wikidata.org/wiki/Q123"})
    out = settle_provider_ids(merged, AggregatedActor(), AggregatedActor())
    assert out.provider_ids == {"wikidata": "Q123"}


@pytest.mark.parametrize(("keep", "withdrawn"), [((), ["tmdb"]), (("wikipedia",), [])])
def test_ids_of_a_spared_page_are_not_withdrawn(keep: tuple[str, ...], withdrawn: list[str]) -> None:
    plan = plan_withdrawal(
        display_name="甲",
        aliases=[],
        field_sources={},
        values={},
        untrusted={"wikipedia": "held"},
        snapshots={"wikipedia": ActorMetadata(name="乙", provider_ids={"tmdb": "123"})},
        kept={},
        order=[],
        locked=frozenset(),
        display_shared=False,
        provider_ids={"tmdb": "123"},
        keep_id_sites=keep,
    )
    assert [w.key for w in plan.provider_ids] == withdrawn


@pytest.mark.parametrize(
    ("claims", "stored", "backing", "unadopted"),
    [
        ({"wikipedia": "a", "javstash": "b"}, None, {}, True),  # 库里没有: 不写
        ({"wikipedia": "a", "javstash": "b"}, "a", {}, False),  # 现值有核对通过的页给着: 留
        ({"wikipedia": "a", "javstash": "b"}, "c", {}, False),  # 现值不在打平的几方里: 留
        ({"wikipedia": "a"}, "b", {"javstash": "b"}, True),  # 现值只靠名字页
        ({"wikipedia": "a", "wikidata": "b"}, None, {}, False),  # 同一来源组内打平: 按原规则
        ({"wikipedia": "a", "javstash": "a", "minnano": "b"}, None, {}, False),  # 没有打平
    ],
)
def test_tie_between_source_groups_is_not_adopted(
    claims: dict[str, str], stored: str | None, backing: dict[str, str], unadopted: bool
) -> None:
    assert tie_unadopted("tmdb", claims, stored, {**claims, **backing}) is unadopted


def test_settle_drops_an_unadopted_tie() -> None:
    results = {
        SiteName.WIKIPEDIA: ActorMetadata(name="甲", provider_ids={"tmdb": "one"}),
        SiteName.JAVSTASH: ActorMetadata(name="甲", provider_ids={"tmdb": "two"}),
    }
    sites = [SiteName.WIKIPEDIA, SiteName.JAVSTASH]
    fetched = merge_actor_metadata(results, profile_sites=sites, image_sites=[])
    tied: set[str] = set()
    out = settle_provider_ids(
        merge_actor_scrape_result(fetched, AggregatedActor()),
        fetched,
        AggregatedActor(),
        {s.value: m for s, m in results.items()},
        tied,
    )
    assert "tmdb" not in out.provider_ids and tied == {"tmdb"}


def test_social_accounts_keep_the_stored_value_on_a_tie() -> None:
    """(fork, Q319 复核) 一人常有几个号: 打平时现值照留, 库里没有的新值照旧不写."""
    claims = {"minnano": "other_one", "wikidata": "stored_one"}
    assert not tie_unadopted("tmdb", claims, "stored_one", {})
    assert not tie_unadopted("tmdb", {"minnano": "a", "wikidata": "b"}, "stored_one", {})
    assert tie_unadopted("instagram", {"minnano": "a", "wikidata": "b"}, None, {})


@pytest.mark.parametrize(("signed", "dropped"), [(["1010058"], False), (["1010058", "2"], True), ([], True)])
def test_name_only_page_with_her_only_dmm_id_backs_the_stored_value(signed: list[str], dropped: bool) -> None:
    """(fork, Q319 复核, 演员 2346) 名字页带着她唯一的 DMM 署名编号: 它给的现值不算「只凭名字」."""
    claims = {"javstash": "Q2"}
    backing = {"wikidata": "Q1", "minnano": "Q2"}
    assert tie_unadopted("wikidata", claims, "Q1", backing, set() if dropped else {"wikidata"}) is dropped
    adopted = {
        "wikidata": ActorMetadata(name="x", provider_ids={"wikidata": "Q1", "fanza": "1010058"}),
    }
    current = AggregatedActor(provider_ids={"wikidata": "Q1"})
    fetched = AggregatedActor(provider_ids={"wikidata": "Q2"}, id_claims={"wikidata": claims})
    merged = settle_provider_ids(
        AggregatedActor(provider_ids={"wikidata": "Q1"}), fetched, current, adopted, None, signed
    )
    assert ("wikidata" not in merged.provider_ids) is dropped


@pytest.mark.parametrize("signed", [["1061062"], ["1061062", "7"], []])
def test_q529_a_signed_id_alone_never_replaces_the_stored_one(signed: list[str]) -> None:
    """(fork, Q529) 改名或重复登记会让她有几个官方号: 只凭「署名号和库里号对不上」不改."""
    fetched = AggregatedActor(provider_ids={"fanza": "1008718"}, id_claims={"fanza": {"wikipedia": "1008718"}})
    current = AggregatedActor(provider_ids={"fanza": "1008718"})
    merged = settle_provider_ids(merge_actor_scrape_result(fetched, current), fetched, current, signed=signed)
    assert merged.provider_ids["fanza"] == "1008718"


@pytest.mark.parametrize(
    ("page_name", "page_aliases", "foreign"),
    [
        ("柏木みあ", [], True),  # 别人的名字
        ("羽月結菜", [], False),  # 展示名
        ("柏木あみ", [], False),  # 她的别名
        ("新名", ["柏木あみ"], False),  # 页面把她的旧名写在括号里
        ("羽月 結菜", [], False),  # 只差空格
        ("", [], False),  # 页面没有名字: 说明不了
    ],
)
def test_q529_the_dmm_page_proves_the_id_foreign_only_by_name(
    page_name: str, page_aliases: list[str], foreign: bool
) -> None:
    page = ActorMetadata(name=page_name, aliases=page_aliases, provider_ids={"fanza": "1008718"})
    assert is_foreign_page(page, "1008718", ["羽月結菜(2019)", "柏木あみ"]) is foreign
    assert is_foreign_page(page, "5", ["羽月結菜"]) is False  # 不是按库里这个号取的页
    assert is_foreign_page(None, "1008718", ["羽月結菜"]) is False


def test_q321_an_id_only_a_name_only_page_backs_is_dropped_on_a_tie() -> None:
    """(fork, Q321) 只凭名字采用的页不写编号; 两个来源组打平时, 只由它给着的现值也撤下."""
    claims = {"wikipedia": "Q2", "minnano": "Q3"}
    fetched = AggregatedActor(provider_ids={"wikidata": "Q2"}, id_claims={"wikidata": claims})
    current = AggregatedActor(provider_ids={"wikidata": "Q1"})
    name_only = {"javstash": ActorMetadata(name="甲", provider_ids={"wikidata": "Q1"})}
    unadopted: set[str] = set()
    merged = settle_provider_ids(
        AggregatedActor(provider_ids={"wikidata": "Q1"}), fetched, current, name_only, unadopted
    )
    assert "wikidata" not in merged.provider_ids and unadopted == {"wikidata"}
