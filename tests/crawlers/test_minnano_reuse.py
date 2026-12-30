"""(fork) minnano 已抓过的演员页不再重抓: 作品兜底来源复用留存页 / 已知网址, 演员刮削跳过搜索, 缩略图规则, 设置接线.

网络一律用假的 WebClient 计请求数, 库与来源库用最小的替身, 不联网.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.app.runtime import build_network_stack
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.sites.minnano import MinnanoActorCrawler, is_minnano_thumbnail
from amane.crawlers.http import HttpClient, capture_detail, collect_details
from amane.crawlers.minnano_reuse import MinnanoReuse, known_minnano_url
from amane.crawlers.sites.minnano_film import MinnanoFilmCrawler
from amane.enums import SiteName
from amane.net.errors import FailureReason, SourceError
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.crawlers.test_rescue_wiki_sources import (
    MN,
    SEARCH,
    _actress_page,
    _female,
    _query,
    _search_page,
    _web,
    _work_page,
)

ACTRESS = f"{MN}/actress1.html"
WORK = f"{MN}/av100.html"


class _Repo:
    """最小的演员库替身: 名字 → 演员 (只有 ``find_actors_like_name``)."""

    def __init__(self, actors: dict[str, list[Any]]) -> None:
        self._actors = actors
        self.lookups = 0

    async def list_actor_identity_records(self, actor_id: int) -> list[Any]:
        actor = next((a for group in self._actors.values() for a in group if a.id == actor_id), None)
        status = getattr(actor, "minnano_status", "accepted")
        return [SimpleNamespace(site="minnano", status=status)]

    async def find_actors_like_name(self, name: str, **_kw: object) -> list[Any]:
        self.lookups += 1
        return self._actors.get(name, [])


class _Store:
    """最小的来源库替身: 固定返回一份留存页."""

    def __init__(self, page: str | None, fetched_at: datetime) -> None:
        self.page, self.fetched_at, self.calls = page, fetched_at, 0

    async def stored_detail_page(self, **kw: str) -> tuple[bytes, datetime] | None:
        self.calls += 1
        assert kw["subject_kind"] == "actor" and kw["site_key"] == "minnano" and kw["detail_url"] == ACTRESS
        return (self.page.encode(), self.fetched_at) if self.page is not None else None


def _actor(actor_id: int = 1, url: str | None = ACTRESS, status: str = "accepted") -> SimpleNamespace:
    raw = {"minnano": {"name": "試験花子", "source_url": url}} if url else {}
    return SimpleNamespace(id=actor_id, raw=raw, minnano_status=status)


def _crawler(
    pages: dict[str, Any], *, days: int = 30, actors: list[Any] | None = None
) -> tuple[MinnanoFilmCrawler, list[tuple[str, dict]], MinnanoReuse]:
    web, requested = _web(pages)
    repo = _Repo({"試験花子": actors if actors is not None else [_actor()]})
    reuse = MinnanoReuse(cast("Any", repo), days=days)
    return MinnanoFilmCrawler(HttpClient(web=web), reuse=reuse), requested, reuse


@pytest.fixture
def stored() -> Any:
    """装一份留存页进来源库槽位 (进程级), 用完清掉."""

    def install(page: str | None, age: timedelta = timedelta(days=1)) -> _Store:
        store = _Store(page, datetime.now(UTC) - age)
        sources_runtime.set_store(cast("Any", store))
        return store

    yield install
    sources_runtime.set_store(None)


def _urls(requested: list[tuple[str, dict]]) -> list[str]:
    return [url for url, _ in requested]


@pytest.mark.asyncio
async def test_stored_page_without_the_title_is_a_miss_with_zero_requests(stored: Any) -> None:
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)))
    crawler, requested, reuse = _crawler({})
    with pytest.raises(SourceError) as info:
        await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert info.value.reason is FailureReason.NOT_FOUND
    assert requested == []
    assert (reuse.page_reuse, reuse.url_reuse, reuse.saved_requests) == (1, 0, 1)


@pytest.mark.asyncio
async def test_stored_page_listing_the_title_costs_one_request(stored: Any) -> None:
    stored(_actress_page())
    crawler, requested, reuse = _crawler({WORK: _work_page()})
    meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert meta is not None and meta.runtime == 150
    assert _urls(requested) == [WORK]  # 没有搜索, 没有取演员页
    assert reuse.page_reuse == 1


@pytest.mark.asyncio
async def test_reused_stored_page_is_put_into_the_capture_as_a_reuse_page(stored: Any) -> None:
    """复用留存的演员页 (没发请求) 得出结论时, 那页原文以 ``origin_kind=reuse`` 进截取: 快照有页面作依据, 原时刻保留."""
    stored(_actress_page())
    crawler, requested, _reuse = _crawler({WORK: _work_page()})
    with collect_details() as capture:
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert meta is not None
    reused = [p for p in capture.pages if p.origin_kind == "reuse"]
    assert len(reused) == 1
    assert reused[0].origin_detail == {"reused": "stored_page"} and reused[0].method == "GET"
    assert b"act-profile" in reused[0].body and reused[0].fetched_at.tzinfo is not None
    assert _urls(requested) == [WORK]


@pytest.mark.asyncio
async def test_known_url_without_stored_page_skips_the_search(stored: Any) -> None:
    stored(None)
    crawler, requested, reuse = _crawler({ACTRESS: _actress_page(), WORK: _work_page()})
    meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert meta is not None
    assert _urls(requested) == [ACTRESS, WORK]  # 少了搜索那一次
    assert SEARCH not in _urls(requested)
    assert (reuse.page_reuse, reuse.url_reuse, reuse.saved_requests) == (0, 1, 0)


@pytest.mark.asyncio
async def test_page_fetched_once_is_shared_by_the_next_title(stored: Any) -> None:
    """没有留存页时第一部片取一次演员页, 同一位演员的下一部片直接用进程内缓存 (0 次演员页请求)."""
    stored(None)
    crawler, requested, reuse = _crawler({ACTRESS: _actress_page(listed=(("av101.html", "tsta00999", "別の作品"),))})
    for _ in range(2):
        with pytest.raises(SourceError):
            await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested) == [ACTRESS]
    assert (reuse.page_reuse, reuse.url_reuse) == (1, 1)


@pytest.mark.asyncio
async def test_stored_page_older_than_days_is_not_used(stored: Any) -> None:
    store = stored(_actress_page(), age=timedelta(days=31))
    crawler, requested, _ = _crawler({ACTRESS: _actress_page(), WORK: _work_page()}, days=30)
    await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert store.calls == 1 and _urls(requested) == [ACTRESS, WORK]  # 过期: 只复用网址


@pytest.mark.asyncio
async def test_zero_days_keeps_the_original_search_flow(stored: Any) -> None:
    store = stored(_actress_page())
    pages = {SEARCH: _search_page(("actress1.html", "試験花子")), ACTRESS: _actress_page(), WORK: _work_page()}
    crawler, requested, reuse = _crawler(pages, days=0)
    assert not reuse.enabled
    await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested) == [SEARCH, ACTRESS, WORK]
    assert store.calls == 0


@pytest.mark.asyncio
async def test_no_known_actor_or_url_falls_back_to_search(stored: Any) -> None:
    stored(None)
    pages = {SEARCH: _search_page(("actress1.html", "試験花子")), ACTRESS: _actress_page(), WORK: _work_page()}
    for actors in ([], [_actor(url=None)]):
        crawler, requested, reuse = _crawler(pages, actors=actors)
        await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert _urls(requested) == [SEARCH, ACTRESS, WORK]
        assert reuse.saved_requests == 0


@pytest.mark.asyncio
async def test_dead_known_url_falls_back_to_search(stored: Any) -> None:
    from tests.crawlers.test_rescue_wiki_sources import _not_found

    stored(None)
    pages = {
        ACTRESS: _not_found(ACTRESS),
        SEARCH: _search_page(("actress1.html", "試験花子")),
        WORK: _work_page(),
    }
    crawler, requested, _ = _crawler(pages)
    # 已知网址 404: 只在原来的搜索流程里再试 (搜索结果指向同一地址, 这里让它第二次也 404 只为数请求)
    with pytest.raises(SourceError):
        await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested)[:2] == [ACTRESS, SEARCH]


def test_known_url_comes_from_raw_snapshot_only_when_it_is_an_actress_page() -> None:
    assert known_minnano_url({"minnano": {"source_url": f"{ACTRESS}?x=1"}}) == ACTRESS
    assert known_minnano_url({"minnano": {"provider_ids": {"minnano": ACTRESS}}}) == ACTRESS
    assert known_minnano_url({"minnano": {"source_url": f"{MN}/av100.html"}}) is None
    assert known_minnano_url({"minnano": {"source_url": "https://example.com/actress1.html"}}) is None
    assert known_minnano_url({}) is None and known_minnano_url(None) is None


# ----- 演员刮削: 已知网址跳过搜索 -----


class _KnownCrawler(MinnanoActorCrawler):
    """真实的 minnano 演员爬虫, 只把发请求的两处换成计数 (搜索 / 取页)."""

    def __init__(self, meta: ActorMetadata | None) -> None:
        super().__init__(HttpClient(web=AsyncMock()))
        self.meta, self.searches, self.scrapes = meta, 0, []

    async def _search_page(self, name: str) -> tuple[str | None, str | None]:
        self.searches += 1
        return ACTRESS, None

    async def _scrape(self, url: str) -> ActorMetadata | None:
        self.scrapes.append(url)
        with capture_detail() as cap:
            cap(
                method="GET",
                url=url,
                final_url=None,
                http_status=200,
                content_type="text/html",
                body=b"<html>actress</html>",
                rendered=False,
            )
        return self.meta


@pytest.mark.asyncio
async def test_actor_scrape_with_known_url_skips_the_search() -> None:
    from amane.handlers.actor_scrape import _fetch_site

    crawler = _KnownCrawler(ActorMetadata(name="試験花子", source_url=ACTRESS))
    raw = {"minnano": {"name": "試験花子", "source_url": ACTRESS, "_stale": {"reason": "timeout", "at": "x"}}}
    meta, hit = await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw=raw, known_url=ACTRESS)
    assert meta is not None and hit is False
    assert crawler.searches == 0 and crawler.scrapes == [ACTRESS]


@pytest.mark.asyncio
async def test_actor_scrape_known_url_name_mismatch_falls_back_to_search() -> None:
    from amane.handlers.actor_scrape import _fetch_site

    crawler = _KnownCrawler(ActorMetadata(name="別人", source_url=ACTRESS))
    raw = {"minnano": {"name": "試験花子", "source_url": ACTRESS}}
    await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw=raw, known_url=ACTRESS)
    assert crawler.searches == 1 and crawler.scrapes == [ACTRESS, ACTRESS]


@pytest.mark.asyncio
async def test_actor_scrape_without_known_url_searches() -> None:
    from amane.handlers.actor_scrape import _fetch_site

    crawler = _KnownCrawler(ActorMetadata(name="試験花子", source_url=ACTRESS))
    await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw={}, known_url=None)
    assert crawler.searches == 1


@pytest_asyncio.fixture
async def real_store(tmp_path: Path) -> AsyncGenerator[SourcesStore]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    yield store
    await store.close()
    await pages.close()


@pytest.mark.asyncio
async def test_actor_page_is_stored_with_the_snapshot_and_read_back(real_store: SourcesStore) -> None:
    """演员刮削把演员页原文存进第一层, ``stored_detail_page`` 按演员与网址取回最新一份."""
    from amane.aggregate.models import SiteObservation
    from amane.crawlers.http import collect_details

    crawler = _KnownCrawler(ActorMetadata(name="試験花子", source_url=ACTRESS))
    with collect_details() as collector:
        meta = await crawler.fetch_known(ACTRESS)
    assert meta is not None and len(collector.pages) == 1
    obs = SiteObservation(
        key="minnano",
        payload=meta.model_dump(exclude_none=False),
        detail_url=ACTRESS,
        fetched_at=datetime.now(UTC),
        pages=list(collector.pages),
    )
    await real_store.record_observations(subject_kind="actor", subject_key="7", observations=[obs], actor_id=7)
    found = await real_store.stored_detail_page(
        subject_kind="actor", subject_key="7", site_key="minnano", detail_url=ACTRESS
    )
    assert found is not None and found[0] == b"<html>actress</html>"
    # 内容没变的后一次观测 (只写 snapshot_seen) 把「最后一次观测」往后推, 页面原文仍是第一次存的那份
    later = datetime.now(UTC) + timedelta(days=3)
    again = SiteObservation(
        key="minnano", payload=obs.payload, detail_url=ACTRESS, fetched_at=later, pages=list(collector.pages)
    )
    await real_store.record_observations(subject_kind="actor", subject_key="7", observations=[again], actor_id=7)
    seen = await real_store.stored_detail_page(
        subject_kind="actor", subject_key="7", site_key="minnano", detail_url=ACTRESS
    )
    assert seen is not None and seen[0] == found[0] and seen[1] > found[1]
    assert (
        await real_store.stored_detail_page(
            subject_kind="actor", subject_key="8", site_key="minnano", detail_url=ACTRESS
        )
        is None
    )


# ----- 缩略图 -----

THUMB = "https://www.minnano-av.com/p_actress_125_125/009/245138.jpg"


def test_minnano_thumbnail_detection() -> None:
    assert is_minnano_thumbnail(THUMB)
    assert not is_minnano_thumbnail("https://img.example/p_actress_125_125/1.jpg")
    assert not is_minnano_thumbnail("https://www.minnano-av.com/actress1.html")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "landed", "expected"),
    [
        ([THUMB, "https://img.example/a.jpg"], {"https://img.example/a.jpg"}, [THUMB, "https://img.example/a.jpg"]),
        (["https://img.example/a.jpg", THUMB], {"https://img.example/a.jpg"}, ["https://img.example/a.jpg"]),
        (["https://img.example/a.jpg", THUMB], set(), ["https://img.example/a.jpg", THUMB]),  # 前一张没下成: 缩略图照下
    ],
)
async def test_thumbnail_is_skipped_only_when_an_earlier_image_landed(
    repo: Any, order: list[str], landed: set[str], expected: list[str]
) -> None:
    from amane.config import ActorScrapingConfig
    from amane.handlers.actor_scrape import ActorScrapeHandler
    from amane.handlers.models import ActorScrapePayload
    from tests.handlers.test_actor_scrape import _FakeFactory
    from tests.sources.test_actor_scrape_sources import _actor

    actor_id = await _actor(repo, "Thumb")
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=True)
    )
    crawler = SimpleNamespace(
        fetch=AsyncMock(return_value=ActorMetadata(name="Thumb", image_urls=order, source_url=ACTRESS))
    )
    asked: list[str] = []

    async def acquire(url: str, *_a: object, **_kw: object) -> Path | None:
        asked.append(url)
        return Path("x") if url in landed else None

    store = SimpleNamespace(
        acquire=acquire, resolve=AsyncMock(return_value=None), unusable_urls=AsyncMock(return_value=set())
    )
    handler = ActorScrapeHandler(
        repo,
        _FakeFactory(cast("dict", {"minnano": crawler})),
        cast("Any", store),
        hot,
        web_client=cast("Any", object()),
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    assert asked == expected


# ----- 设置接线 -----


def test_zero_days_disables_reuse_in_network_stack() -> None:
    hot = HotSettings()
    assert hot.scraping.minnano_film_page_reuse_days == 30
    repo = cast("Any", _Repo({}))
    assert build_network_stack(hot, repo=repo).factory._minnano_reuse is not None
    assert build_network_stack(hot).factory._minnano_reuse is None  # 没传库 = 不复用
    hot.scraping.minnano_film_page_reuse_days = 0
    assert build_network_stack(hot, repo=repo).factory._minnano_reuse is None


@pytest.mark.asyncio
async def test_factory_hands_the_reuse_to_the_film_crawler() -> None:
    hot = HotSettings()
    hot.scraping.minnano_film_page_reuse_days = 12
    stack = build_network_stack(hot, repo=cast("Any", _Repo({})))
    crawler = await stack.factory.get(SiteName.MINNANO_FILM)
    assert isinstance(crawler, MinnanoFilmCrawler)
    assert crawler._reuse is not None and crawler._reuse.days == 12


@pytest.mark.asyncio
async def test_stored_page_validity_follows_the_setting(stored: Any) -> None:
    """同一份 40 天前的留存页: days = 60 时能用 (只取作品页), days = 30 时不能用 (要取演员页)."""
    stored(_actress_page(), age=timedelta(days=40))
    crawler, requested, _ = _crawler({WORK: _work_page()}, days=60)
    assert await crawler.fetch(_query(actors=[_female("試験花子")])) is not None
    assert _urls(requested) == [WORK]
    crawler, requested, _ = _crawler({ACTRESS: _actress_page(), WORK: _work_page()}, days=30)
    await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested) == [ACTRESS, WORK]


# ----- 审核后补的规则 -----


def _q_released(release: str | None) -> Any:
    from amane.aggregate.models import AggregatedMetadata
    from amane.crawlers.models import SearchQuery

    return SearchQuery(
        "TSTA-123",
        content_type=_query().content_type,
        partial_result=AggregatedMetadata(
            number="TSTA-123", actors=[_female("試験花子")], release=release, release_digital=None
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["held", "suspect", "foreign", "unchecked"])
async def test_only_accepted_identity_is_reused(stored: Any, status: str) -> None:
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)))
    pages = {SEARCH: _search_page(("actress1.html", "試験花子")), ACTRESS: _actress_page(), WORK: _work_page()}
    crawler, requested, reuse = _crawler(pages, actors=[_actor(status=status)])
    assert await crawler.fetch(_query(actors=[_female("試験花子")])) is not None
    assert _urls(requested)[0] == SEARCH  # 没走复用, 照原流程搜索
    assert (reuse.page_reuse, reuse.url_reuse) == (0, 0)


@pytest.mark.asyncio
async def test_new_release_does_not_trust_an_old_page(stored: Any) -> None:
    """发售日不早于「页面观测时刻 − 7 天」: 旧页不下结论, 改取实时页 (这次的页列着这部片, 所以命中)."""
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)), age=timedelta(days=2))
    crawler, requested, _ = _crawler({ACTRESS: _actress_page(), WORK: _work_page()})
    released = (datetime.now(UTC) - timedelta(days=3)).date().isoformat()
    assert await crawler.fetch(_q_released(released)) is not None
    assert _urls(requested) == [ACTRESS, WORK]


@pytest.mark.asyncio
async def test_old_release_trusts_the_stored_page(stored: Any) -> None:
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)), age=timedelta(days=2))
    crawler, requested, _ = _crawler({})
    with pytest.raises(SourceError):
        await crawler.fetch(_q_released("2020-01-01"))
    assert requested == []


@pytest.mark.asyncio
async def test_memory_cache_expires_after_12_hours_and_store_wins_when_newer(stored: Any) -> None:
    from amane.crawlers.minnano_reuse import KnownActress

    stored(None)
    reuse = MinnanoReuse(cast("Any", _Repo({})), days=30)
    known = KnownActress(url=ACTRESS, actor_id=1)
    reuse._memory[ACTRESS] = (datetime.now(UTC) - timedelta(hours=13), "old")
    assert await reuse.stored_page(known) is None and ACTRESS not in reuse._memory
    reuse._memory[ACTRESS] = (datetime.now(UTC) - timedelta(hours=11), "memory")
    page = await reuse.stored_page(known)
    assert page is not None and page.text == "memory"
    stored("from-store", age=timedelta(hours=1))  # 来源库的观测更晚: 以它为准
    page = await reuse.stored_page(known)
    assert page is not None and page.text == "from-store"


_EMPTY_PROFILE = '<html><body><div class="act-profile"><h2>試験花子</h2></div></body></html>'


@pytest.mark.asyncio
async def test_profile_page_with_zero_cards_is_a_valid_miss(stored: Any) -> None:
    stored(_EMPTY_PROFILE)
    crawler, requested, _reuse = _crawler({})
    with pytest.raises(SourceError) as info:
        await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert requested == [] and info.value.detail == "not_found_reused"  # 0 次请求, 不重取, 不搜索
    # 没有留存页时实时取一次: 0 张卡片的页也是有效页, 不再搜索
    stored(None)
    crawler, requested, _ = _crawler({ACTRESS: _EMPTY_PROFILE})
    with pytest.raises(SourceError) as info:
        await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested) == [ACTRESS] and info.value.detail == "TSTA-123"  # 实时页判的未命中不算 reused


@pytest.mark.asyncio
async def test_page_without_act_profile_counts_as_not_fetched(stored: Any) -> None:
    stored("<html><body>blocked</body></html>")
    pages = {
        ACTRESS: "<html><head><title>みんなのAV.com</title></head><body></body></html>",  # 站点的页面, 但不是演员页
        SEARCH: _search_page(("actress1.html", "試験花子")),
        WORK: _work_page(),
    }
    crawler, requested, _ = _crawler(pages)
    # 留存页不是演员页 → 取实时页 (也不是) → 没取到, 退回原来的搜索 (搜索结果指向同一地址, 页面仍不是演员页, 最终未命中)
    with pytest.raises(SourceError):
        await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert _urls(requested)[:2] == [ACTRESS, SEARCH]


@pytest.mark.asyncio
async def test_engine_records_reused_miss_reason() -> None:
    from collections import defaultdict

    from amane.aggregate import build_graph, execute_graph
    from amane.crawlers.minnano_reuse import REUSED_MISS_DETAIL
    from amane.crawlers.models import SearchQuery
    from tests.aggregate.test_engine import DB, K1

    class Reusing:
        async def fetch(self, query: Any, options: Any = None) -> None:
            raise SourceError(FailureReason.NOT_FOUND, detail=REUSED_MISS_DETAIL)

    state = await execute_graph(build_graph(defaultdict(lambda: [DB]), {}), {K1: Reusing()}, SearchQuery("X"))
    (att,) = state.attempts
    assert (att.outcome, att.reason) == ("miss", "not_found_reused")


# ----- 演员搜索精确命中: 不再取第二次 -----


def _recording_web(pages: dict[str, str], *, final: str | None = None) -> tuple[AsyncMock, list[str]]:
    """假 WebClient: 像真的那样把每个应答交给当前的页面截取器 (``net.recording``), 带实际的终址."""
    from amane.net.recording import get_page_sink

    requested: list[str] = []

    async def get_text(url: str, **_kw: object) -> str:
        requested.append(url)
        text = pages[url]
        sink = get_page_sink()
        if sink is not None:
            sink(
                method="GET",
                url=url,
                final_url=final,
                http_status=200,
                content_type="text/html",
                body=text.encode(),
                rendered=False,
            )
        return text

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return web, requested


def _exact_hit_page() -> str:
    return (
        '<html><head><link rel="canonical" href="https://www.minnano-av.com/actress1.html"/></head><body>'
        '<div class="act-profile"><h2>試験花子</h2></div></body></html>'
    )


@pytest.mark.asyncio
async def test_exact_search_hit_is_parsed_without_a_second_request() -> None:
    from amane.crawlers.http import collect_details

    search = "https://www.minnano-av.com/search_result.php?search_scope=actress&search_word=%E8%A9%A6%E9%A8%93%E8%8A%B1%E5%AD%90&search=Go"
    web, requested = _recording_web({search: _exact_hit_page()}, final=ACTRESS)
    crawler = MinnanoActorCrawler(HttpClient(web=web))
    with collect_details() as collector:
        meta = await crawler.fetch("試験花子")
    assert meta is not None and meta.name == "試験花子" and meta.source_url == ACTRESS
    assert requested == [search]  # 1 次请求
    # 第一层原文是真实的搜索请求记录: 网址是搜索地址, 终址 / 状态码 / 类型 / 渲染标记按实际值; 演员页网址在快照的 source_url
    (page,) = collector.pages
    assert (page.url, page.final_url, page.http_status, page.content_type, page.rendered) == (
        search,
        ACTRESS,
        200,
        "text/html",
        False,
    )
    assert page.body == _exact_hit_page().encode()


@pytest.mark.asyncio
async def test_non_exact_search_hit_takes_two_requests_and_keeps_only_the_actress_page() -> None:
    from amane.crawlers.http import collect_details

    search = "https://www.minnano-av.com/search_result.php?search_scope=actress&search_word=%E8%A9%A6%E9%A8%93%E8%8A%B1%E5%AD%90&search=Go"
    web, requested = _recording_web({search: _search_page(("actress1.html", "試験花子")), ACTRESS: _exact_hit_page()})
    crawler = MinnanoActorCrawler(HttpClient(web=web))
    with collect_details() as collector:
        meta = await crawler.fetch("試験花子")
    assert meta is not None and requested == [search, ACTRESS]
    assert [p.url for p in collector.pages] == [ACTRESS]  # 搜索结果列表页不留


# ----- 演员刮削: 只用判定通过的已知网址 -----


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "uses_known"), [("accepted", True), ("held", False), ("suspect", False)])
async def test_handler_uses_known_url_only_for_accepted_identity(repo: Any, status: str, uses_known: bool) -> None:
    from amane.config import ActorScrapingConfig
    from amane.db.repos.actor_field_reviews import ActorIdentityDraft as Draft
    from amane.handlers.actor_scrape import ActorScrapeHandler
    from amane.handlers.models import ActorScrapePayload
    from tests.handlers.test_actor_scrape import _FakeFactory
    from tests.sources.test_actor_scrape_sources import _actor as make_actor

    actor_id = await make_actor(repo, "試験花子")
    actor = await repo.get_actor(actor_id)
    actor.raw = {"minnano": {"name": "試験花子", "source_url": ACTRESS}}
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id,
        [
            Draft(
                site="minnano",
                evidence="confirmed",
                status=status,
                common_films=1,
                listed_films=1,
                reason="",
                detail={},
                snapshot_fetched_at=None,
            )
        ],
    )
    crawler = _KnownCrawler(ActorMetadata(name="試験花子", source_url=ACTRESS))
    hot = HotSettings(actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], download_images=False))
    handler = ActorScrapeHandler(repo, _FakeFactory(cast("dict", {"minnano": crawler})), AsyncMock(), hot)
    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert (crawler.searches == 0) is uses_known


@pytest.mark.asyncio
async def test_stored_page_is_found_after_many_unchanged_observations_with_different_bytes(
    real_store: SourcesStore,
) -> None:
    """资料相同、页面字节不同, 连续观测 6 次: 只有第一次存了正文, 第 6 次仍能取回."""
    from amane.aggregate.models import SiteObservation
    from amane.crawlers.http import PageCapture

    payload = ActorMetadata(name="試験花子", source_url=ACTRESS).model_dump(exclude_none=False)
    first: bytes | None = None
    for n in range(6):
        cap = PageCapture()
        body = f"<html>actress {n}</html>".encode()
        first = first or body
        cap(
            method="GET",
            url=ACTRESS,
            final_url=None,
            http_status=200,
            content_type="text/html",
            body=body,
            rendered=False,
        )
        obs = SiteObservation(
            key="minnano",
            payload=payload,
            detail_url=ACTRESS,
            fetched_at=datetime.now(UTC) + timedelta(minutes=n),
            pages=list(cap.pages),
        )
        await real_store.record_observations(subject_kind="actor", subject_key="9", observations=[obs], actor_id=9)
    found = await real_store.stored_detail_page(
        subject_kind="actor", subject_key="9", site_key="minnano", detail_url=ACTRESS
    )
    assert found is not None and found[0] == first


@pytest.mark.asyncio
async def test_fresh_page_is_trusted_even_for_a_new_release(stored: Any) -> None:
    """1 天内的页 (含进程缓存) 不做新片判断: 同一位演员的第二部新片不再取实时页."""
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)), age=timedelta(hours=2))
    crawler, requested, _ = _crawler({})
    released = datetime.now(UTC).date().isoformat()
    with pytest.raises(SourceError):
        await crawler.fetch(_q_released(released))
    assert requested == []


@pytest.mark.asyncio
async def test_not_found_reused_only_when_no_request_was_sent(stored: Any) -> None:
    """两位演员: 一位靠留存页判未命中 (0 请求), 另一位没有已知页面要实时搜索 → 记普通 not_found."""
    stored(_actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)))
    web, requested = _web({})
    other_search = (
        "https://www.minnano-av.com/search_result.php?search_scope=actress&search_word=%E4%BB%96%E4%BA%BA&search=Go"
    )
    web, requested = _web({other_search: _search_page()})
    repo = _Repo({"試験花子": [_actor()]})
    reuse = MinnanoReuse(cast("Any", repo), days=30)
    crawler = MinnanoFilmCrawler(HttpClient(web=web), reuse=reuse)
    with pytest.raises(SourceError) as info:
        await crawler.fetch(_query(actors=[_female("試験花子"), _female("他人")]))
    assert requested and info.value.detail == "TSTA-123"


def test_only_declared_actor_sources_accept_a_known_url() -> None:
    """(PR 255) 跳过搜索直接取页只给声明了的来源: javdb 补抓任务与 minnano 记下的网址靠它生效."""
    from amane.crawlers.actor.base import ActorCrawler
    from amane.crawlers.actor.sites.javdb import JavDBActorCrawler

    assert JavDBActorCrawler.accepts_known_url and MinnanoActorCrawler.accepts_known_url
    assert not ActorCrawler.accepts_known_url
