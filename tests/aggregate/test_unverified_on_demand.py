"""(fork, Q579) 按需站在字段链上、又当兜底站: 没有参照也没凑够独立佐证时, 一个字段也不取它."""

from __future__ import annotations

from typing import Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.models import AggregateResult
from amane.crawlers.models import SearchQuery
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_on_demand import DB, DMM, FIELDS, NUMBER, _db_film, _priority

LIB = "javlibrary"


async def _run(crawlers: dict[str, MockCrawler], *, late: bool = False) -> AggregateResult:
    sites = frozenset(crawlers) - {DMM}
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority(list(crawlers)),
        rescue_sites=sites,
        rescue_fields=dict.fromkeys(sites, FIELDS[DB]),
        on_demand_sites=sites,
        on_demand_late_sites=frozenset({DB}) if late else frozenset(),
        costar_supplement=False,
    )


@pytest.mark.asyncio
async def test_single_unverified_on_demand_result_writes_no_field() -> None:
    result = await _run({DMM: MockCrawler(None), LIB: MockCrawler(_db_film())})

    assert result.metadata.title is None and result.metadata.release is None
    assert not result.metadata.actors and not result.metadata.thumb_urls and not result.metadata.tags
    assert not any(str(source).startswith(LIB) for source in result.field_sources.values())
    assert [d["dimensions"] for d in result.identity_disputes] == [["rescue_unverified"]]
    assert result.unverified_keys == [LIB]
    assert result.raw[LIB]["_identity"]["state"] == "disputed"  # 快照照留, 等身份待审


@pytest.mark.asyncio
async def test_second_round_result_corroborates_the_first_round_one() -> None:
    """javdb 放第二轮时, 仍能和第一轮没通过的结果互相印证."""
    later: dict[str, Any] = {"source_url": "https://javdb.example.test/v/abc"}
    crawlers = {DMM: MockCrawler(None), LIB: MockCrawler(_db_film()), DB: MockCrawler(_db_film(**later))}

    result = await _run(crawlers, late=True)

    assert result.metadata.title is not None
    assert result.unverified_keys == [] and result.identity_disputes == []
