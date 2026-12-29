"""第一层观测的收集 (引擎 ``_fetch_one``): 真请求成功收快照与页面, 缓存复用不收, 没找到 / 对不上 / 出错记尝试."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, execute_graph
from amane.aggregate.engine import _normalize_source_text, aggregate, title_noise_patterns
from amane.crawlers.http import capture_detail, capture_response, record_direct_page
from amane.crawlers.models import FilmActor, MediaMetadata, SearchHint, SearchQuery
from amane.net.errors import FailureReason, SourceError
from amane.utils.text import strip_number_prefix
from tests.aggregate.test_engine import DB, DMM, K1, K2, MockCrawler, _full_metadata, compile_priority


class PageCrawler(MockCrawler):
    """像真爬虫那样在详情阶段截到一个页面."""

    final_url = "https://x.test/detail/1?x"

    async def fetch(self, query, options=None):
        with capture_detail() as cap:
            cap(
                method="GET",
                url="https://x.test/detail/1",
                final_url=self.final_url,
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


class _TokenPageCrawler(PageCrawler):
    final_url = "https://u:pw@x.test/detail/1?x=1&token=SECRET#access_token=T"


@pytest.mark.asyncio
async def test_detail_url_fallback_to_the_captured_page_is_redacted() -> None:
    """第 2 轮建议 3: 没有 source_url、退回用详情页 final_url 当快照键时, 先打码 (userinfo / token / fragment)."""
    meta = _full_metadata(number="X", source_url=None)
    state = await execute_graph(_graph(DB), {K1: _TokenPageCrawler(meta)}, SearchQuery("X"))
    assert state.observations[0].detail_url == "https://***@x.test/detail/1?x=1&token=***#access_token=***"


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


@pytest.mark.asyncio
async def test_source_url_tracking_params_are_normalized_before_the_snapshot() -> None:
    """dmm 的 ``i3_ord`` (搜索名次) 不属于内容: 快照里的 source_url 规范化, 同一部片名次不同时哈希相同; raw 与第一层是同一份."""
    from amane.db import raw_archive

    async def run(rank: int):
        meta = _full_metadata(number="X", source_url=f"https://x.test/d/?id=abc&i3_ref=search&i3_ord={rank}")
        fp = compile_priority([DB], {}, {})
        return await aggregate(SearchQuery("X"), {K1: PageCrawler(meta)}, field_priority=fp)

    first, second = await run(1), await run(7)
    (obs1,), (obs2,) = first.observations, second.observations
    assert obs1.payload["source_url"] == "https://x.test/d/?id=abc" and obs1.detail_url == obs1.payload["source_url"]
    assert first.raw[K1]["source_url"] == obs1.payload["source_url"]  # 写进 raw 的就是这个规范值
    assert raw_archive.payload_sha256(obs1.payload) == raw_archive.payload_sha256(obs2.payload)
    assert raw_archive.payload_sha256(first.raw[K1]) == raw_archive.payload_sha256(obs1.payload)
    assert first.metadata.source_urls[K1] == "https://x.test/d/?id=abc"


@pytest.mark.asyncio
async def test_source_url_without_tracking_params_is_left_alone() -> None:
    meta = _full_metadata(number="X", source_url="https://x.test/detail/9")
    fp = compile_priority([DB], {}, {})
    result = await aggregate(SearchQuery("X"), {K1: PageCrawler(meta)}, field_priority=fp)
    assert result.observations[0].payload["source_url"] == "https://x.test/detail/9"


@pytest.mark.asyncio
async def test_local_nfo_source_url_is_not_normalized() -> None:
    """建议 1(a): 旧 NFO (local_nfo) 没有页面, source_url 是它唯一留着的原网址, 不规范化 (其它站照常规范化)."""
    from amane.enums import SiteName

    url = "https://dmm.test/d/?id=abc&i3_ref=search&i3_ord=3"
    meta = _full_metadata(number="X", source_url=url)
    fp = compile_priority([SiteName.LOCAL_NFO], {}, {})
    result = await aggregate(SearchQuery("X"), {SiteName.LOCAL_NFO: PageCrawler(meta)}, field_priority=fp)
    (obs,) = result.observations
    assert obs.payload["source_url"] == url and result.raw[SiteName.LOCAL_NFO]["source_url"] == url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        pytest.param("circuit_open", id="circuit_open"),
        pytest.param("account_suspended", id="account_suspended"),
        pytest.param("budget_exhausted", id="budget_exhausted"),
    ],
)
async def test_skips_without_a_request_write_no_fetch_attempt(detail: str) -> None:
    """熔断 / 账号停用 / 预算用完 / 逐请求闸门拦下 (detail 同上) = 没真发请求: 第一层不写 fetch_attempts, 也不收观测."""
    reason = {
        "circuit_open": FailureReason.LOGIN_REQUIRED,
        "account_suspended": FailureReason.ACCOUNT_SUSPENDED,
        "budget_exhausted": FailureReason.RATE_LIMITED,
    }[detail]
    state = await execute_graph(_graph(DB), {K1: RaisingCrawler(SourceError(reason, detail=detail))}, SearchQuery("X"))
    assert state.attempts == [] and state.observations == []
    assert K1 in state.circuit_skipped


@pytest.mark.asyncio
async def test_real_failure_still_writes_an_attempt_next_to_skips() -> None:
    state = await execute_graph(
        _graph(DB), {K1: RaisingCrawler(SourceError(FailureReason.TIMEOUT, detail="boom"))}, SearchQuery("X")
    )
    assert [a.outcome for a in state.attempts] == ["error"]


@pytest.mark.asyncio
async def test_on_demand_site_not_triggered_writes_no_attempt_or_observation() -> None:
    """按需站没触发: 前两段只用旧快照、没请求, 第三段也不请求 -> 没有观测也没有尝试 (fetch_attempts 只记真发出去的请求)."""
    from amane.aggregate.engine import ON_DEMAND_NOT_TRIGGERED
    from tests.aggregate.test_on_demand import DB as ODB
    from tests.aggregate.test_on_demand import DMM as ODMM
    from tests.aggregate.test_on_demand import _complete, _db_film, _run

    dmm = MockCrawler(_complete())
    odb = MockCrawler(_db_film())
    result = await _run({ODMM: dmm, ODB: odb}, route=[ODMM])
    assert odb.fetch_calls == []  # 没请求
    assert result.skip_reasons.get(ODB) == ON_DEMAND_NOT_TRIGGERED
    assert not [a for a in result.attempts if a.key == ODB]
    assert not [o for o in result.observations if o.key == ODB]


@pytest.mark.asyncio
async def test_known_url_detail_page_is_captured(monkeypatch: pytest.MonkeyPatch) -> None:
    """已知详情地址 (``_fetch_known``) 直接取详情页时, 页面同样被第一层截到."""
    from amane.crawlers.base import Crawler
    from amane.crawlers.http import collect_details

    async def scrape_with_page(self, url, options=None):
        from amane.crawlers.http import _detail_sink

        sink = _detail_sink()
        assert sink is not None  # 在 capture_detail() 里
        sink(method="GET", url=url, final_url=url, http_status=200, content_type="text/html", body=b"x", rendered=False)
        return _full_metadata(number="X")

    class _Probe(Crawler):
        base_url = "https://x.test"
        _scrape = scrape_with_page

        def __init__(self) -> None:
            self._profile = type("P", (), {"reuse_known_url": True})()

        @property
        def logger(self):  # type: ignore[override]
            return type("L", (), {"info": lambda *a, **k: None})()

        async def _search(self, query, options=None):
            return None

        @property
        def profile(self):  # type: ignore[override]
            return self._profile

    crawler = _Probe()
    from amane.crawlers.models import FetchOptions

    with collect_details() as collector:
        found = await crawler._fetch_known(SearchQuery("X"), FetchOptions(known_url="https://x.test/v/1"))
    assert found is not None and len(collector.pages) == 1


@pytest.mark.parametrize(
    ("number", "title", "expected"),
    [
        ("RBD-582", "RBD-582 標題", "標題"),
        ("T28-595", "T28-595 びしょ濡れ", "びしょ濡れ"),
        ("RBD-582", "別の作品 RBD-582", "別の作品 RBD-582"),
        ("RBD-582", None, None),
    ],
)
def test_source_text_normalization_strips_number_prefix_from_title(
    number: str, title: str | None, expected: str | None
) -> None:
    """任何站的标题开头是本片番号都在聚合入口剥掉, 不只 javlibrary."""
    meta = MediaMetadata(number=number, title=title)
    assert _normalize_source_text(meta).title == expected


async def _title_of(title: str) -> tuple[str | None, str | None]:
    """聚合一部片, 返回 (取值后的标题, 第一层快照里的标题)."""
    meta = _full_metadata(number="RBD-582", title=title)
    fp = compile_priority([DB], {}, {})
    result = await aggregate(SearchQuery("RBD-582"), {K1: PageCrawler(meta)}, field_priority=fp)
    return result.metadata.title, result.observations[0].payload["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("美人教師【圧倒的4K映像でヌク！】", "美人教師"),
        ("【特典付き】RBD-582 美人教師（BOD）", "美人教師"),
        ("美人教師【MGSだけのおまけ映像付き+10分】", "美人教師"),
        ("【前編】美人教師", "【前編】美人教師"),
        ("【圧倒的4K映像でヌク！】", "【圧倒的4K映像でヌク！】"),
    ],
)
async def test_title_noise_is_stripped_at_value_taking_not_in_snapshot(title: str, expected: str) -> None:
    """词表清洗只作用于取值: 第一层快照里的标题保持来源原文 (只去番号前缀), 改词表不会让快照变."""
    value, snapshot = await _title_of(title)
    assert value == expected
    assert snapshot == strip_number_prefix(title, "RBD-582")


@pytest.mark.asyncio
async def test_title_noise_uses_configured_patterns() -> None:
    with title_noise_patterns([r"【自分用】"]):
        assert (await _title_of("美人教師【自分用】（BOD）"))[0] == "美人教師（BOD）"
    with title_noise_patterns([]):
        assert (await _title_of("美人教師（BOD）"))[0] == "美人教師（BOD）"


class _SearchThen(PageCrawler):
    """先发一次搜索请求 (详情阶段之外), 再按设定返回 / 抛错."""

    def __init__(self, meta: MediaMetadata | None, exc: Exception | None = None) -> None:
        super().__init__(meta)
        self._exc = exc

    async def fetch(self, query, options=None):
        capture_response(
            method="GET",
            url="https://x.test/search?q=X",
            http_status=200,
            content_type="text/html",
            body=b"<html>s</html>",
        )
        if self._exc is not None:
            raise self._exc
        if self._result is None:
            return None
        return await super().fetch(query, options)


@pytest.mark.asyncio
async def test_only_miss_attempts_carry_search_pages() -> None:
    """搜索阶段的页面只有「没找到」才并进尝试; 出错与线索对不上的尝试只带详情页."""
    wrong = _full_metadata(number="X", release="2010-01-01", actors=[FilmActor(name="他人")])
    query = SearchQuery("X", hint=SearchHint(year=2024, actors=("本人",)))
    crawlers = {
        K1: _SearchThen(None),
        K2: _SearchThen(None, RuntimeError("boom")),
        "javbus:ja": _SearchThen(wrong),
    }
    state = await execute_graph(_graph(DB, DMM, "javbus:ja"), crawlers, query)
    got = {a.key: a for a in state.attempts}
    assert got[K1].outcome == "miss" and [p.url for p in got[K1].pages] == ["https://x.test/search?q=X"]
    assert got[K2].outcome == "error" and got[K2].pages == []
    mismatch = got["javbus:ja"]
    assert mismatch.outcome == "clue_mismatch"
    assert "https://x.test/search?q=X" not in [p.url for p in mismatch.pages]


@pytest.mark.asyncio
async def test_http_site_without_any_page_is_listed_and_warned() -> None:
    """HTTP 站取到了结果却没有页面 (爬虫漏截): 收集器列出这个站, 引擎记一条 warning; 有页面的站不列."""
    from structlog.testing import capture_logs

    from amane.aggregate.models import ObservationCollector

    meta = _full_metadata(number="X", plot="<p>简介</p>")
    with capture_logs() as logs:
        missing = await execute_graph(_graph(DB), {K1: MockCrawler(meta)}, SearchQuery("X"))
        present = await execute_graph(_graph(DB), {K1: PageCrawler(meta)}, SearchQuery("X"))
    warned = [e for e in logs if e["event"] == "observation without page"]
    assert [e["key"] for e in warned] == [K1]  # 只有没留页面的那次

    only_missing, only_present = ObservationCollector(), ObservationCollector()
    for obs in missing.observations:
        only_missing.add_observation(obs)
    for obs in present.observations:
        only_present.add_observation(obs)
    assert only_missing.pages_missing_sites == [K1] and only_present.pages_missing_sites == []


class _ProbingCrawler:
    """检索没结果, 再按编号直接开两页 (像 DMM 的通販页兜底), 最后答复「没有」."""

    def __init__(self, *errors: Exception) -> None:
        self._errors = errors

    async def fetch(self, query, options=None):
        for index, error in enumerate(self._errors):
            record_direct_page(f"https://x.test/mono/{index}", "直接开页", error)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        ([SourceError(FailureReason.NOT_FOUND, http_status=404)], ("miss", None, None)),
        (
            [SourceError(FailureReason.SERVER_ERROR, http_status=503), SourceError(FailureReason.NOT_FOUND)],
            ("error", "http_error", 503),
        ),
        ([SourceError(FailureReason.TIMEOUT), SourceError(FailureReason.NOT_FOUND)], ("error", "timeout", None)),
        ([TimeoutError()], ("error", "TimeoutError", None)),
    ],
)
async def test_failed_direct_probe_is_not_a_miss(errors: list[Exception], expected: tuple) -> None:
    """任一直开候选没请求成 (非 404 / 没有状态码) 就不能记成没有这部片, 不管后面的候选怎么答."""
    state = await execute_graph(_graph(DB), {K1: _ProbingCrawler(*errors)}, SearchQuery("X"))
    (att,) = state.attempts
    assert (att.outcome, att.reason, att.http_status) == expected
