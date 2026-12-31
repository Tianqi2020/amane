"""演员刮削接入第一层: 真请求的快照 / 页面 / 失败尝试写进 sources.db (subject_kind=actor), 缓存复用不记, 写失败不挡刮削,
演员头像下载按演员与来源站记 resource_fetches."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.sites.xslist import XsListActorCrawler
from amane.crawlers.http import HttpClient, capture_detail, capture_response
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind
from amane.lineage import append_only as ao
from amane.net.errors import FailureReason, SourceError
from amane.net.recording import note_exit
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, decode_payload
from amane.sources import runtime as sources_runtime
from tests.handlers.test_actor_scrape import _FakeFactory
from tests.media.test_resource_recheck import _Client, _png

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

AVATAR = "https://img.example/a.jpg"


class _PageActorCrawler:
    """像真爬虫那样发请求 (截到一个页面); ``meta`` 为 ``None`` 或 ``error`` 时是没找到 / 出错."""

    def __init__(self, site: str, meta: ActorMetadata | None, error: Exception | None = None) -> None:
        self.site, self.meta, self.error, self.calls = site, meta, error, 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        with capture_detail() as cap:
            cap(
                method="GET",
                url=f"https://{self.site}.test/{name}",
                final_url=None,
                http_status=200 if self.meta else 404,
                content_type="text/html",
                body=f"<html>{self.site}</html>".encode(),
                rendered=False,
            )
        if self.error is not None:
            raise self.error
        return self.meta


@pytest.fixture
def hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncGenerator[SourcesStore]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    yield store
    sources_runtime.set_store(None)
    await store.close()
    await pages.close()


async def _actor(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(number=f"AS-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor_id


def _crawlers(**kw: _PageActorCrawler) -> _FakeFactory:
    return _FakeFactory(cast("dict", kw))


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_writes_snapshots_pages_and_attempts(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    actor_id = await _actor(repo, "Alice")
    minnano = _PageActorCrawler(
        "minnano", ActorMetadata(name="Alice", birthday="2000-01-01", source_url="https://minnano.test/Alice")
    )
    gfriends = _PageActorCrawler("gfriends", None)  # 没找到
    handler = ActorScrapeHandler(repo, _crawlers(minnano=minnano, gfriends=gfriends), AsyncMock(), hot, web_client=None)

    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    (snap,) = await ao.history_rows(conn, "snapshots")
    assert (snap["subject_kind"], snap["subject_key"], snap["actor_id"], snap["site_key"]) == (
        "actor",
        str(actor_id),  # 对象键是 actor_id, 不是展示名: 改名 / 合并后取代链不断
        actor_id,
        "minnano",
    )
    assert (
        snap["metadata_id"] is None
        and snap["time_basis"] == "observed"
        and snap["detail_url"] == "https://minnano.test/Alice"
    )
    stored = decode_payload(snap["payload"])
    assert stored["birthday"] == "2000-01-01"
    actor = await repo.get_actor(actor_id)
    assert actor is not None and stored == actor.raw["minnano"]  # 第一层的快照就是写进 raw 的那份
    (attempt,) = await ao.history_rows(conn, "fetch_attempts")
    assert (attempt["subject_kind"], attempt["site_key"], attempt["outcome"], attempt["http_status"]) == (
        "actor",
        "gfriends",
        "miss",
        None,  # 没有截页面, 也就没有页面上的状态码
    )
    # D1 = a (本分支放宽到 minnano): 演员刮削只存声明了详情阶段截取 (``capture_detail``) 的来源的页面, 目前只有 minnano 演员页,
    # 供作品兜底来源 minnano_film 复用; 没找到的 gfriends 的页面不存 (搜索阶段的页面不进尝试记录)
    pages = await ao.history_rows(conn, "page_fetches")
    assert [p["url"] for p in pages] == ["https://minnano.test/Alice"] and snap["page_shas"]
    assert not [p for p in pages if p["attempt_id"] is not None]

    # 内容没变: 只写 seen
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    assert len(await ao.history_rows(conn, "snapshots")) == 1 and len(await ao.history_rows(conn, "snapshot_seen")) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_cache_reuse_is_not_recorded(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    actor_id = await _actor(repo, "Cached")
    hot.actor_scraping.cache_max_age_days = 0
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"minnano": {"name": "Cached", "height": 155}, "gfriends": {"name": "Cached"}}
    await repo.save_actor(actor)
    minnano, gfriends = _PageActorCrawler("minnano", None), _PageActorCrawler("gfriends", None)
    handler = ActorScrapeHandler(repo, _crawlers(minnano=minnano, gfriends=gfriends), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))).success
    assert minnano.calls == gfriends.calls == 0
    conn = await sources.connection()
    assert await ao.history_rows(conn, "snapshots") == [] and await ao.history_rows(conn, "fetch_attempts") == []


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_error_is_an_error_attempt(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    actor_id = await _actor(repo, "Err")
    minnano = _PageActorCrawler("minnano", None, SourceError(FailureReason.TIMEOUT, http_status=504))
    gfriends = _PageActorCrawler("gfriends", ActorMetadata(name="Err", image_urls=[AVATAR]))
    handler = ActorScrapeHandler(repo, _crawlers(minnano=minnano, gfriends=gfriends), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    (attempt,) = await ao.history_rows(conn, "fetch_attempts")
    assert (attempt["site_key"], attempt["outcome"], attempt["reason"], attempt["http_status"]) == (
        "minnano",
        "error",
        "timeout",
        504,
    )
    assert [s["site_key"] for s in await ao.history_rows(conn, "snapshots")] == ["gfriends"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("detail", "status", "note"),
    [
        ("exits_cooling", None, "unsent: exits_cooling"),
        ("HTTP 429", 429, None),
        ("challenge_page", 429, "challenge_page"),
    ],
)
async def test_actor_attempt_tells_our_cooldown_from_a_site_429(
    repo: Repository, hot: HotSettings, sources: SourcesStore, detail: str, status: int | None, note: str | None
) -> None:
    """(fork, Q487) 出口冷却没发出的请求和站点真回的 429 落库后能分开; 发过的请求记出口."""
    actor_id = await _actor(repo, "Cooling")
    error = SourceError(FailureReason.RATE_LIMITED, http_status=429, detail=detail)

    class _Sent(_PageActorCrawler):
        async def fetch(self, name: str) -> ActorMetadata | None:
            note_exit(f"https://{self.site}.test/{name}", "jp1")
            return await super().fetch(name)

    minnano = _Sent("minnano", None, error)
    gfriends = _PageActorCrawler("gfriends", ActorMetadata(name="Cooling", image_urls=[AVATAR]))
    handler = ActorScrapeHandler(repo, _crawlers(minnano=minnano, gfriends=gfriends), AsyncMock(), hot, web_client=None)

    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    (attempt,) = await ao.history_rows(conn, "fetch_attempts")

    assert (attempt["reason"], attempt["http_status"], attempt["note"], attempt["exit"]) == (
        "rate_limited",
        status,
        note,
        "jp1",
    )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        (FailureReason.LOGIN_REQUIRED, "circuit_open"),
        (FailureReason.ACCOUNT_SUSPENDED, "account_suspended"),
        (FailureReason.RATE_LIMITED, "budget_exhausted"),
    ],
)
async def test_actor_scrape_skips_without_a_request_write_no_attempt(
    repo: Repository, hot: HotSettings, sources: SourcesStore, reason: FailureReason, detail: str
) -> None:
    """熔断 / 账号停用 / 预算用尽 (没真发请求): ``invoke_source`` 吞掉异常返回 None 后也不补写 miss, 第一层 fetch_attempts 里没有这个站."""
    actor_id = await _actor(repo, "Skipped")
    minnano = _PageActorCrawler("minnano", None, SourceError(reason, detail=detail))
    gfriends = _PageActorCrawler("gfriends", ActorMetadata(name="Skipped", image_urls=[AVATAR]))
    handler = ActorScrapeHandler(repo, _crawlers(minnano=minnano, gfriends=gfriends), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    assert await ao.history_rows(conn, "fetch_attempts") == []
    assert [s["site_key"] for s in await ao.history_rows(conn, "snapshots")] == ["gfriends"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_survives_a_broken_sources_store(repo: Repository, hot: HotSettings, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Broken")
    sources_runtime.set_store(SourcesStore(tmp_path / "missing-dir" / "deeper" / SOURCES_DB_NAME))
    try:
        minnano = _PageActorCrawler("minnano", ActorMetadata(name="Broken", birthday="1999-09-09"))
        handler = ActorScrapeHandler(
            repo,
            _crawlers(minnano=minnano, gfriends=_PageActorCrawler("gfriends", None)),
            AsyncMock(),
            hot,
            web_client=None,
        )
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert result.success
        saved = await repo.get_actor(actor_id)
        assert saved is not None and saved.birthday == "1999-09-09"
    finally:
        sources_runtime.set_store(None)


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_avatar_download_is_recorded_with_actor_and_site(
    repo: Repository, hot: HotSettings, sources: SourcesStore, resource_store: ResourceStore
) -> None:
    hot.actor_scraping.download_images = True
    actor_id = await _actor(repo, "Pic")
    gfriends = _PageActorCrawler("gfriends", ActorMetadata(name="Pic", image_urls=[AVATAR]))
    handler = ActorScrapeHandler(
        repo,
        _crawlers(minnano=_PageActorCrawler("minnano", None), gfriends=gfriends),
        resource_store,
        hot,
        web_client=cast("WebClient", _Client(_png())),
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    (row,) = await ao.history_rows(conn, "resource_fetches")
    assert (
        row["url"],
        row["outcome"],
        row["kind"],
        row["subject_kind"],
        row["subject_key"],
        row["actor_id"],
        row["site_key"],
    ) == (
        AVATAR,
        "ok",
        "actor",
        "actor",
        str(actor_id),  # 对象键是 actor_id, 不是展示名: 改名后第一层记录仍对得上同一个演员
        actor_id,
        "gfriends",
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_source_url_is_normalized_like_movies(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    """详情网址去掉 i3_ord 之类的无关参数: 第一层快照、detail_url 与 Actor.raw 里是同一个规范形式, 内容不变哈希不变."""
    actor_id = await _actor(repo, "Norm")
    dirty = "https://MINNANO.test/Norm?id=7&i3_ord=3&utm_source=x#frag"
    clean = "https://minnano.test/Norm?id=7"
    meta = ActorMetadata(name="Norm", birthday="2001-02-03", source_url=dirty)
    crawlers = _crawlers(minnano=_PageActorCrawler("minnano", meta), gfriends=_PageActorCrawler("gfriends", None))
    handler = ActorScrapeHandler(repo, crawlers, AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    (snap,) = await ao.history_rows(conn, "snapshots")
    assert snap["detail_url"] == clean and decode_payload(snap["payload"])["source_url"] == clean
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw["minnano"]["source_url"] == clean

    crawlers2 = _crawlers(
        minnano=_PageActorCrawler(
            "minnano", meta.model_copy(update={"source_url": dirty.replace("i3_ord=3", "i3_ord=9")})
        ),
        gfriends=_PageActorCrawler("gfriends", None),
    )
    handler2 = ActorScrapeHandler(repo, crawlers2, AsyncMock(), hot, web_client=None)
    assert (await handler2.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    assert len(await ao.history_rows(conn, "snapshots")) == 1 and len(await ao.history_rows(conn, "snapshot_seen")) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_snapshot_chain_survives_a_rename(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    """建议 4: 对象键是 actor_id, 演员改名后新旧快照仍在同一条取代链上."""
    actor_id = await _actor(repo, "Before")
    meta = ActorMetadata(name="Before", birthday="2000-01-01", source_url="https://minnano.test/x")
    handler = ActorScrapeHandler(
        repo,
        _crawlers(minnano=_PageActorCrawler("minnano", meta), gfriends=_PageActorCrawler("gfriends", None)),
        AsyncMock(),
        hot,
        web_client=None,
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.name = "After"
    await repo.save_actor(actor)
    changed = ActorMetadata(name="After", birthday="2001-02-03", source_url="https://minnano.test/x")
    handler = ActorScrapeHandler(
        repo,
        _crawlers(minnano=_PageActorCrawler("minnano", changed), gfriends=_PageActorCrawler("gfriends", None)),
        AsyncMock(),
        hot,
        web_client=None,
    )
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))).success
    conn = await sources.connection()
    rows = await ao.history_rows(conn, "snapshots")
    assert len(rows) == 2 and {r["subject_key"] for r in rows} == {str(actor_id)}
    old, new = sorted(rows, key=lambda r: r["id"])
    assert old["superseded_by"] == new["id"] and new["superseded_by"] is None


def _xslist(search: str, model: str) -> XsListActorCrawler:
    """真爬虫, 客户端像 ``HttpClient`` 一样把取到的页面交给当前截取器."""

    async def get_html(url: str) -> str:
        text = search if "/search?" in url else model
        capture_response(
            method="GET", url=url, http_status=None, content_type="text/html", body=text.encode(), rendered=True
        )
        return text

    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = get_html
    client.access_gate.return_value = (None, False)
    return XsListActorCrawler(client=client)


_XSLIST_HIT = '<ul class="r"><li><h3><a title="Alice" href="/en/model/1.html">Alice</a></h3></li></ul>'
_XSLIST_MODEL = (
    '<h1><span itemprop="name">Alice</span></h1><h2>Alice Profile:</h2><p>Born: n/a</p><div id="footer"></div>'
)


@pytest.mark.parametrize(
    ("search", "model", "outcome", "urls"),
    [
        (_XSLIST_HIT, _XSLIST_MODEL, None, ["/search?query=Alice&lg=en", "/en/model/1.html"]),
        ("<p>No results found.</p>", "", "miss", ["/search?query=Alice&lg=en"]),
        (_XSLIST_HIT, "<p>half page</p>", "error", ["/search?query=Alice&lg=en", "/en/model/1.html"]),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_xslist_pages_are_stored(
    repo: Repository, sources: SourcesStore, search: str, model: str, outcome: str | None, urls: list[str]
) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.XSLIST], image_sites=[], download_images=False)
    )
    factory = _FakeFactory(cast("dict", {"xslist": _xslist(search, model)}))
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

    conn = await sources.connection()
    pages = await ao.history_rows(conn, "page_fetches")
    assert [p["url"] for p in pages] == [f"https://xslist.org{url}" for url in urls]
    assert all(p["page_sha256"] for p in pages)
    attempts = await ao.history_rows(conn, "fetch_attempts")
    assert [a["outcome"] for a in attempts] == ([] if outcome is None else [outcome])
    assert all(p["attempt_id" if outcome else "snapshot_id"] is not None for p in pages)
