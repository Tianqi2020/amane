"""聚合: 实体发售日 / 配信日沿 RELEASE 链各自取值, release 实体优先, 来源指向给出该日期的站."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, execute_graph
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName
from tests.aggregate.test_engine import MockCrawler

DB, DMM, BUS = SiteName.JAVDB, SiteName.DMM, SiteName.JAVBUS


@pytest.mark.parametrize(
    ("desc", "chain", "metas", "expected", "source"),
    [
        (
            "实体日来自链上靠后的站, 压过靠前站的配信日",
            [DMM, DB],
            {DMM: {"release": "2025-07-25", "release_digital": "2025-07-25"}, DB: {"release_physical": "2025-07-24"}},
            ("2025-07-24", "2025-07-24", "2025-07-25"),
            "javdb",
        ),
        (
            "只有配信日",
            [DMM, DB],
            {DMM: {"release": "2025-07-25", "release_digital": "2025-07-25"}, DB: {}},
            ("2025-07-25", None, "2025-07-25"),
            "dmm",
        ),
        (
            "同站两个日期都有, 链上先到先得",
            [DB, DMM],
            {
                DB: {"release": "2024-02-22", "release_physical": "2024-02-22"},
                DMM: {"release": "2024-02-23", "release_physical": "2024-02-22", "release_digital": "2024-02-23"},
            },
            ("2024-02-22", "2024-02-22", "2024-02-23"),
            "javdb",
        ),
        (
            "无站声明日期种类时保持原值与来源",
            [BUS, DB],
            {BUS: {"release": "2024-01-01"}, DB: {"release": "2024-01-02"}},
            ("2024-01-01", None, None),
            "javbus",
        ),
        (
            "原值来自不声明的站, 实体日覆盖并改来源",
            [BUS, DB],
            {BUS: {"release": "2024-01-01"}, DB: {"release_physical": "2023-12-20"}},
            ("2023-12-20", "2023-12-20", None),
            "javdb",
        ),
        (
            "全空",
            [BUS],
            {BUS: {}},
            (None, None, None),
            None,
        ),
    ],
    ids=["physical_later", "digital_only", "same_site_both", "undeclared", "override_undeclared", "empty"],
)
@pytest.mark.asyncio
async def test_release_dates(desc, chain, metas, expected, source) -> None:
    fp = defaultdict(lambda: list(chain))
    graph = build_graph(fp, {})
    crawlers = {str(site): MockCrawler(MediaMetadata(number="X", **fields)) for site, fields in metas.items()}
    state = await execute_graph(graph, crawlers, SearchQuery("X"))
    result = state.result
    assert (result.release, result.release_physical, result.release_digital) == expected, desc
    assert result.field_sources.get(MetadataField.RELEASE) == source


@pytest.mark.asyncio
async def test_digital_first_site_does_not_hide_physical_date() -> None:
    """链首站只有配信日, 靠后的站有实体日: release 取实体日, 两个日期各自记录."""
    chain = [DMM, BUS]
    graph = build_graph(defaultdict(lambda: list(chain)), {})
    crawlers = {
        str(DMM): MockCrawler(MediaMetadata(number="X", release="2021-07-13", release_digital="2021-07-13")),
        str(BUS): MockCrawler(MediaMetadata(number="X", release="2021-07-22", release_physical="2021-07-22")),
    }
    state = await execute_graph(graph, crawlers, SearchQuery("X"))
    result = state.result
    assert (result.release, result.release_physical, result.release_digital) == (
        "2021-07-22",
        "2021-07-22",
        "2021-07-13",
    )
    assert result.field_sources[MetadataField.RELEASE] == "javbus"
