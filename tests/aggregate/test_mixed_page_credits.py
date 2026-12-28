"""(fork) 拆人认定的混页: 只凭它所在站的署名不添人 (``engine._without_mixed_credits``)."""

from typing import Any

import pytest

from amane.aggregate.actor_identity import identity_key
from amane.aggregate.engine import aggregate
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, SiteName
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import _priority

DB, AVB, WIKI = SiteName.JAVDB, SiteName.AVBASE, SiteName.AVWIKI
GONE, KEPT = "涼南佳奈", "涼花くるみ"
#: (番号, 混页所在站署名, 别的来源署名): 两边只差混页的那个写法
FILMS = [
    ("HJMO-513", [GONE, "末広純"], [KEPT, "末広純"]),
    ("HJMO-492", [GONE, "皆川るい", "藤井レイラ"], [KEPT, "皆川るい", "藤井レイラ"]),
    ("HJMO-441", [GONE, "皆月ひかる", "辻井ほのか"], [KEPT, "皆月ひかる", "辻井ほのか"]),
    ("DVDMS-638", [GONE, "宇佐木あいか", "藍澤りく"], [KEPT, "宇佐木あいか", "藍澤りく"]),
    ("HUNBL-051", [GONE, "岬あずさ", "芦名はるき"], ["岬あずさ", KEPT, "芦名はるき"]),
    ("HUBLK-043", ["泉りおん", "有村のぞみ", GONE, "柏木こなつ"], ["泉りおん", "有村のぞみ", KEPT, "柏木こなつ"]),
]


PAIR = (frozenset({identity_key(KEPT)}), frozenset({identity_key(GONE)}))


async def _cast(
    number: str,
    lists: dict[SiteName, list[str]],
    mixed: dict[str, frozenset[str]],
    pairs: tuple[tuple[frozenset[str], frozenset[str]], ...] = (),
) -> list[str]:
    crawlers: dict[str, Any] = {
        site: MockCrawler(
            MediaMetadata(
                number=number, title="作品", actors=[FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]
            )
        )
        for site, names in lists.items()
    }
    result = await aggregate(
        SearchQuery(number), crawlers, _priority(list(lists)), mixed_credits=mixed, split_pairs=pairs
    )
    return [a.name for a in result.metadata.actors]


@pytest.mark.asyncio
@pytest.mark.parametrize(("number", "mixed_list", "others"), FILMS, ids=[f[0] for f in FILMS])
async def test_a_credit_only_from_the_mixed_page_site_adds_nobody(
    number: str, mixed_list: list[str], others: list[str]
) -> None:
    lists = {DB: mixed_list, AVB: others, WIKI: others}
    assert GONE in await _cast(number, lists, {})
    cast = await _cast(number, lists, {identity_key(GONE): frozenset({"javdb"})})
    assert GONE not in cast
    assert KEPT in cast


@pytest.mark.asyncio
@pytest.mark.parametrize(("number", "mixed_list", "others"), FILMS, ids=[f[0] for f in FILMS])
async def test_the_other_half_keeps_the_seat_the_source_gave_the_credit(
    number: str, mixed_list: list[str], others: list[str]
) -> None:
    """别的来源证实的另一位放回名单来源原来写混页名字的座次, 不排到末位."""
    lists = {DB: mixed_list, AVB: others, WIKI: others}
    cast = await _cast(number, lists, {identity_key(GONE): frozenset({"javdb"})}, (PAIR,))
    assert GONE not in cast
    assert cast.index(KEPT) == mixed_list.index(GONE)
    assert len(cast) == len(set(cast))


@pytest.mark.asyncio
async def test_another_independent_source_still_backs_the_name() -> None:
    cast = await _cast("AA-001", {DB: [GONE], AVB: [GONE]}, {identity_key(GONE): frozenset({"javdb"})})
    assert cast == [GONE]
