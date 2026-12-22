"""(fork) 没有简介的演员的整理说明: 措辞、取数与不生成的情形."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import select

from amane.config import HotSettings, ScrapingConfig
from amane.db.actor_summary import LibraryWorks, compose_summary, first_listed_work, spoken_date, writes_summary
from amane.db.models import Actor, ActorIdentityRecord, FacetKind, Metadata
from amane.enums import ActorGender, Language, MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository

_WORKS = LibraryWorks(count=12, first="2015-03-01", last="2023-05-09", studios=("A社", "B社", "C社", "D社"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1990-01-02", "1990 年 1 月 2 日"),
        ("1990-11-00", "1990 年 11 月"),
        ("1990-00-00", "1990 年"),
        ("1990", "1990 年"),
        ("", None),
        (None, None),
        ("不明", None),
    ],
)
def test_spoken_date(value: str | None, expected: str | None) -> None:
    assert spoken_date(value) == expected


# (id, 演员字段, 库内作品, 资料站最早作品, 别名, 期望)
_COMPOSE_CASES: list[tuple[str, dict[str, Any], LibraryWorks, str | None, list[str], str | None]] = [
    (
        "资料齐全",
        {"gender": ActorGender.FEMALE, "birthday": "1990-01-02", "birthplace": "東京都"},
        _WORKS,
        "2012-10-13",
        ["やまだはなこ", "Yamada Hanako", "山田華子", "山田花子"],
        "AV 女优，1990 年 1 月 2 日出生，出生地为東京都。资料站列出的最早作品发售于 2012 年 10 月。"
        "片库收录 12 部作品，发售于 2015 年 3 月至 2023 年 5 月，主要片商为 A社、B社、C社。其他艺名：山田華子。",
    ),
    (
        "只有一部作品, 没有别的资料",
        {},
        LibraryWorks(count=1, first="2015-03-01", last="2015-03-01", studios=("A社",)),
        None,
        [],
        "片库收录 1 部作品，发售于 2015 年 3 月，片商为 A社。",
    ),
    (
        "资料站的最早作品不早于库内: 不重复写",
        {"gender": ActorGender.MALE, "birthday": "1990-00-00"},
        LibraryWorks(count=2, first="2015-03-01", last="2015-03-20"),
        "2015-03-01",
        [],
        "AV 男优，1990 年出生。片库收录 2 部作品，发售于 2015 年 3 月。",
    ),
    (
        "库里没有作品",
        {"birthplace": " "},
        LibraryWorks(),
        "2012-10-13",
        [],
        "资料站列出的最早作品发售于 2012 年 10 月。",
    ),
    ("作品没有日期与片商", {}, LibraryWorks(count=3), None, ["山田華子"], None),
    (
        "艺名太多",
        {},
        LibraryWorks(count=3, studios=("Prestige",)),
        None,
        ["名一", "名二", "名三", "名四", "名五"],
        "片库收录 3 部作品，主要片商为 Prestige。其他艺名：名一、名二、名三、名四等 5 个。",
    ),
    ("没有任何作品资料", {"birthday": "1990-01-02", "birthplace": "東京都"}, LibraryWorks(), None, ["山田華子"], None),
]


@pytest.mark.parametrize(
    ("fields", "works", "listed", "aliases", "expected"),
    [case[1:] for case in _COMPOSE_CASES],
    ids=[case[0] for case in _COMPOSE_CASES],
)
def test_compose(
    fields: dict[str, Any], works: LibraryWorks, listed: str | None, aliases: list[str], expected: str | None
) -> None:
    actor = Actor(name="山田花子", **fields)
    assert compose_summary(actor, works=works, first_listed=listed, aliases=aliases) == expected


def test_first_listed_work_needs_an_accepted_complete_list() -> None:
    raw = {
        "javdb": {"films_complete": False, "films_oldest": "2009-01-01"},
        "avbase": {"films_complete": True, "films_oldest": "2010-01-01"},
        "minnano": {"films_complete": True, "films_oldest": "2012-10-13"},
        "sougouwiki": {"films_complete": True, "films_oldest": "2013"},
        "broken": "不是 dict",
    }
    assert first_listed_work(raw, {"javdb", "minnano", "sougouwiki", "broken", "absent"}) == "2012-10-13"
    assert first_listed_work(raw, {"javdb"}) is None
    assert first_listed_work(None, {"minnano"}) is None


@pytest.mark.parametrize(
    ("language", "expected"), [(Language.ZH_CN, True), (Language.ZH_TW, True), (Language.EN, False)]
)
def test_only_for_chinese(language: Language, expected: bool) -> None:
    hot = HotSettings(scraping=ScrapingConfig(field_language={MetadataField.PLOT: language}))
    assert writes_summary(hot) is expected


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_summaries(repo: Repository) -> None:
    for number, actors, studio, release in (
        ("SM-1", ["山田花子"], "A社", "2015-03-01"),
        ("SM-2", ["山田花子", "佐藤"], "B社", "2016-04-01"),
        ("SM-3", ["山田花子"], "B社", None),
        ("SM-4", ["山田花子"], "C社", "2011-01-01"),
    ):
        await repo.upsert_metadata(number=number, actors=actors, studio=studio, release=release)
    facets, _ = await repo.list_facets(FacetKind.ACTOR)
    actors = await repo.get_actors([a.id for a in facets if a.id is not None])
    by_name = {a.name: a for a in actors}
    hanako, sato = by_name["山田花子"], by_name["佐藤"]
    assert hanako.id is not None and sato.id is not None
    page = {"films_complete": True, "films_oldest": "2012-10-13"}
    hanako.raw = {"minnano": page, "avbase": {**page, "films_oldest": "2001-01-01"}}
    await repo.save_actor(hanako, aliases=[])
    async with repo._write_session() as session:
        for site, status in (("minnano", "accepted"), ("avbase", "foreign")):
            session.add(ActorIdentityRecord(actor_id=hanako.id, site=site, evidence="confirmed", status=status))
        discarded = (await session.exec(select(Metadata).where(Metadata.number == "SM-4"))).one()
        discarded.discarded_at = datetime.now(UTC)
        session.add(discarded)
        await session.commit()
    sato.overview = "网站写的简介。"

    summaries = await repo.actor_summaries([hanako, sato], {hanako.id: ["山田華子"]})

    assert summaries == {
        hanako.id: "资料站列出的最早作品发售于 2012 年 10 月。"
        "片库收录 3 部作品，发售于 2015 年 3 月至 2016 年 4 月，主要片商为 B社、A社。其他艺名：山田華子。"
    }
    assert await repo.actor_summaries([sato]) == {}
