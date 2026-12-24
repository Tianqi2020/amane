"""页面没取到与页面上没有分开记: 结果打标记、缓存模式重新请求、不覆盖已有的完整名单. 番号与名字都是编的."""

from __future__ import annotations

import pytest

from amane.aggregate.engine import _keep_full_cast
from amane.aggregate.stale import retry_decision
from amane.crawlers import partial
from amane.crawlers.models import MediaMetadata, SearchQuery, film_actors
from amane.crawlers.same_number import FileDuration
from amane.crawlers.sites.dmm import DmmCrawler
from amane.net.errors import FailureKind, RequestError, RequestFailure
from tests.crawlers.test_preferred_id import _BUGSERIES, _GOLDBUG, _PAGES, _crawler

URL = "https://video.dmm.co.jp/av/content/?id=zzz00001"


def _failing(urls: list[str], status: int | None) -> DmmCrawler:
    crawler = _crawler(urls)

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        if url == _BUGSERIES:
            raise RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message="x", status=status))
        return _PAGES.get(url)

    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "marks"), [(503, ["edition"]), (404, [])])
async def test_unfetched_candidate_marks_the_pick_but_a_missing_page_does_not(status: int, marks: list[str]) -> None:
    duration = FileDuration(131 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)

    meta = await _failing([_BUGSERIES, _GOLDBUG], status).fetch(SearchQuery("BUG-023", file_duration=duration))

    assert meta is not None
    assert meta.partial == marks


def test_partial_snapshot_is_requested_again() -> None:
    assert retry_decision({"number": "ZZZ-001", "partial": ["edition"]}) == "retry"
    assert retry_decision({"number": "ZZZ-001"}) == "reuse"


@pytest.mark.parametrize(
    ("previous", "kept"),
    [
        ({"source_url": URL, "actors": [{"name": "架空花子"}, {"name": "架空月子"}]}, 2),
        ({"source_url": URL, "actors": [{"name": "架空花子"}], "partial": ["cast"]}, 0),
        ({"source_url": URL + "x", "actors": [{"name": "架空花子"}]}, 0),
    ],
)
def test_incomplete_cast_keeps_the_full_list_of_the_same_page(previous: dict[str, object], kept: int) -> None:
    meta = MediaMetadata(number="ZZZ-001", source_url=URL, partial=[partial.CAST])

    _keep_full_cast(meta, previous)

    assert len(meta.actors) == kept
    assert meta.partial == ["cast"]


def test_complete_result_is_not_touched() -> None:
    meta = MediaMetadata(number="ZZZ-001", source_url=URL, actors=film_actors(["架空星子"]))

    _keep_full_cast(meta, {"source_url": URL, "actors": [{"name": "架空花子"}]})

    assert [actor.name for actor in meta.actors] == ["架空星子"]
