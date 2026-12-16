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
from amane.crawlers.http import HttpClient, capture_detail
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


def _actor(actor_id: int = 1, url: str | None = ACTRESS) -> SimpleNamespace:
    raw = {"minnano": {"name": "試験花子", "source_url": url}} if url else {}
    return SimpleNamespace(id=actor_id, raw=raw)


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
    assert (reuse.page_reuse, reuse.url_reuse, reuse.saved_requests) == (1, 0, 2)


@pytest.mark.asyncio
async def test_stored_page_listing_the_title_costs_one_request(stored: Any) -> None:
    stored(_actress_page())
    crawler, requested, reuse = _crawler({WORK: _work_page()})
    meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert meta is not None and meta.runtime == 150
    assert _urls(requested) == [WORK]  # 没有搜索, 没有取演员页
    assert reuse.page_reuse == 1


@pytest.mark.asyncio
async def test_known_url_without_stored_page_skips_the_search(stored: Any) -> None:
    stored(None)
    crawler, requested, reuse = _crawler({ACTRESS: _actress_page(), WORK: _work_page()})
    meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
    assert meta is not None
    assert _urls(requested) == [ACTRESS, WORK]  # 少了搜索那一次
    assert SEARCH not in _urls(requested)
    assert (reuse.page_reuse, reuse.url_reuse, reuse.saved_requests) == (0, 1, 1)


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

    async def _search(self, name: str) -> str | None:
        self.searches += 1
        return ACTRESS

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
    meta, hit = await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw=raw)
    assert meta is not None and hit is False
    assert crawler.searches == 0 and crawler.scrapes == [ACTRESS]


@pytest.mark.asyncio
async def test_actor_scrape_known_url_name_mismatch_falls_back_to_search() -> None:
    from amane.handlers.actor_scrape import _fetch_site

    crawler = _KnownCrawler(ActorMetadata(name="別人", source_url=ACTRESS))
    raw = {"minnano": {"name": "試験花子", "source_url": ACTRESS}}
    await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw=raw)
    assert crawler.searches == 1 and crawler.scrapes == [ACTRESS, ACTRESS]


@pytest.mark.asyncio
async def test_actor_scrape_without_known_url_searches() -> None:
    from amane.handlers.actor_scrape import _fetch_site

    crawler = _KnownCrawler(ActorMetadata(name="試験花子", source_url=ACTRESS))
    await _fetch_site(SiteName.MINNANO, crawler, ["試験花子"], {}, legacy_raw={})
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

    store = SimpleNamespace(acquire=acquire)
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
