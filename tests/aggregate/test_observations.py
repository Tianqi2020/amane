"""第一层观测的收集 (引擎 ``_fetch_one``): 真请求成功收快照与页面, 缓存复用不收, 没找到 / 对不上 / 出错记尝试."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, execute_graph
from amane.aggregate.engine import aggregate
from amane.crawlers.http import capture_detail
from amane.crawlers.models import FilmActor, SearchHint, SearchQuery
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import DB, DMM, K1, K2, MockCrawler, _full_metadata, compile_priority


class PageCrawler(MockCrawler):
    """像真爬虫那样在详情阶段截到一个页面."""

    async def fetch(self, query, options=None):
        with capture_detail() as cap:
            cap(
                method="GET",
                url="https://x.test/detail/1",
                final_url="https://x.test/detail/1?x",
                http_status=200,
                content_type="text/html",
                body=b"<html>ok</html>",
                rendered=False,
            )
            return await super().fetch(query, options)


class RaisingCrawler:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def fetch(self, query, options=None):
        raise self._exc


def _graph(*sites: str):
    return build_graph(defaultdict(lambda: list(sites)), {})


@pytest.mark.asyncio
async def test_real_request_is_observed_with_pages() -> None:
    meta = _full_metadata(number="X", plot="<p>简介</p>")
    state = await execute_graph(_graph(DB), {K1: PageCrawler(meta)}, SearchQuery("X"))
    (obs,) = state.observations
    assert obs.key == K1 and state.attempts == []
    # 快照就是写进 raw 的那份规范值 (长文本已归一)
    fetched = state.fetched[K1]
    assert fetched is not None and obs.payload == fetched.model_dump()
    assert obs.detail_url == meta.source_url or obs.detail_url == "https://x.test/detail/1?x"
    assert [p.body for p in obs.pages] == [b"<html>ok</html>"]
    assert obs.fetched_at.tzinfo is not None and obs.duration_ms is not None


@pytest.mark.asyncio
async def test_detail_url_falls_back_to_captured_page() -> None:
    meta = _full_metadata(number="X", source_url=None)
    state = await execute_graph(_graph(DB), {K1: PageCrawler(meta)}, SearchQuery("X"))
    assert state.observations[0].detail_url == "https://x.test/detail/1?x"


@pytest.mark.asyncio
async def test_cache_reuse_is_not_observed() -> None:
    crawler = MockCrawler(_full_metadata(number="X"))
    snapshot = _full_metadata(number="X", title="Cached").model_dump()
    state = await execute_graph(_graph(DB), {K1: crawler}, SearchQuery("X"), db_cache={"javdb": snapshot})
    assert crawler.fetch_calls == []
    assert state.observations == [] and state.attempts == []


@pytest.mark.asyncio
async def test_none_is_a_miss_attempt() -> None:
    state = await execute_graph(
        _graph(DB, DMM), {K1: PageCrawler(None), K2: MockCrawler(_full_metadata(number="X"))}, SearchQuery("X")
    )
    assert [o.key for o in state.observations] == [K2]
    (att,) = state.attempts
    assert att.key == K1 and att.outcome == "miss" and [p.http_status for p in att.pages] == [200]


@pytest.mark.asyncio
async def test_clue_mismatch_is_an_attempt_not_an_observation() -> None:
    wrong = _full_metadata(number="X", release="2010-01-01", actors=[FilmActor(name="他人")])
    query = SearchQuery("X", hint=SearchHint(year=2024, actors=("本人",)))
    state = await execute_graph(_graph(DB), {K1: PageCrawler(wrong)}, query)
    assert state.observations == []
    (att,) = state.attempts
    assert att.outcome == "clue_mismatch" and att.pages
    assert K1 in state.clue_mismatch


@pytest.mark.asyncio
async def test_errors_are_attempts_with_reason() -> None:
    crawlers = {
        K1: RaisingCrawler(SourceError(FailureReason.TIMEOUT, http_status=504)),
        K2: RaisingCrawler(SourceError(FailureReason.NOT_FOUND)),
    }
    state = await execute_graph(_graph(DB, DMM), crawlers, SearchQuery("X"))
    got = {a.key: a for a in state.attempts}
    assert got[K1].outcome == "error" and got[K1].reason == "timeout" and got[K1].http_status == 504
    assert got[K2].outcome == "miss"
    assert state.observations == []


@pytest.mark.asyncio
async def test_unexpected_exception_is_an_error_attempt() -> None:
    state = await execute_graph(_graph(DB), {K1: RaisingCrawler(RuntimeError("boom"))}, SearchQuery("X"))
    (att,) = state.attempts
    assert att.outcome == "error" and att.reason == "RuntimeError"


@pytest.mark.asyncio
async def test_aggregate_result_carries_observations() -> None:
    crawler = PageCrawler(_full_metadata(number="X"))
    fp = compile_priority([DB], {}, {})
    result = await aggregate(SearchQuery("X"), {K1: crawler}, field_priority=fp)
    assert [o.key for o in result.observations] == [K1]
    # 没取到任何数据的路径也带出尝试
    empty = await aggregate(SearchQuery("X"), {K1: MockCrawler(None)}, field_priority=fp)
    assert [a.key for a in empty.attempts] == [K1] and empty.observations == []
