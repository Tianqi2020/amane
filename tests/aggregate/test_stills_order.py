"""(fork) 剧照各来源组的先后: 小样图组让位给有大图地址的组, 别的版次排最后而不是丢掉."""

from __future__ import annotations

import pytest

from amane.aggregate.stills_order import order_stills
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, _film, _run

BIG = ["https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"]
SMALL = ["https://pics.dmm.co.jp/digital/video/abc00001/abc00001-1.jpg"]
OTHER = ["https://img.example/abc-1.jpg"]


@pytest.mark.parametrize(
    ("groups", "product", "edition", "expected"),
    [
        ({"dmm": BIG, "javbus": OTHER}, set(), set(), ["dmm", "javbus"]),
        ({"r18dev:zh_cn": SMALL, "javbus": BIG, "javdb": OTHER}, set(), set(), ["javbus", "javdb", "r18dev:zh_cn"]),
        ({"r18dev:zh_cn": [*SMALL, *BIG], "javbus": BIG}, set(), set(), ["r18dev:zh_cn", "javbus"]),  # 混着大图的不算
        ({"r18dev:zh_cn": SMALL}, set(), set(), ["r18dev:zh_cn"]),
        ({"dmm": BIG, "javbus": BIG}, set(), {"dmm"}, ["javbus", "dmm"]),
        ({"dmm": BIG, "r18dev:zh_cn": SMALL}, set(), {"dmm"}, ["r18dev:zh_cn", "dmm"]),  # 同版次的小图仍先于别的版次
        ({"dmm": BIG, "javbus": BIG}, {"dmm"}, {"dmm"}, ["javbus"]),
        ({"dmm": BIG}, {"dmm"}, set(), ["dmm"]),
        ({"dmm": [], "javbus": OTHER}, set(), set(), ["javbus"]),
        ({}, {"dmm"}, {"dmm"}, []),
    ],
)
def test_order(groups: dict[str, list[str]], product: set[str], edition: set[str], expected: list[str]) -> None:
    ordered = order_stills(groups, other_product=product, other_edition=edition)
    assert list(ordered) == expected
    assert all(ordered[key] == groups[key] for key in ordered)


@pytest.mark.asyncio
async def test_engine_keeps_the_other_edition_as_the_last_group() -> None:
    crawlers = {
        DMM: MockCrawler(_film(title="【AIリマスター】タイトル", extrafanart=BIG)),
        DB: MockCrawler(_film(extrafanart=SMALL)),
        BUS: MockCrawler(_film(extrafanart=OTHER)),
    }
    result = await _run(crawlers, route=[DMM, DB, BUS])
    assert list(result.metadata.extrafanart_urls.items()) == [(BUS, OTHER), (DB, SMALL), (DMM, BIG)]
