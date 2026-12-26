"""(fork) 「查无」记忆: 有效期内不再请求, 出错的不算, 手动重刮与规则改动后重新问."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.models import FetchAttempt
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.scrape_cover import CoverOutcome
from amane.media.pipeline import MaterializedImages
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType
from amane.sources import answered
from amane.sources import runtime as sources_runtime
from amane.sources.answered import SiteAnswer, known_miss_keys, load_movie_answers
from amane.sources.store import SourcesStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

_NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)  # 晚于各站「旧的没有作废」的时间


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    found = SourcesStore(tmp_path / "sources.db")
    previous = sources_runtime.get_store()
    sources_runtime.set_store(found)
    yield found
    sources_runtime.set_store(previous)
    await found.close()


def _attempt(site: str, outcome: str, reason: str | None, ago: timedelta, now: datetime = _NOW) -> FetchAttempt:
    return FetchAttempt(key=site, outcome=outcome, fetched_at=now - ago, reason=reason)


@pytest.mark.asyncio
async def test_only_definite_recent_misses_are_remembered(store: SourcesStore) -> None:
    day = timedelta(days=1)
    await store.record_observations(
        subject_kind="movie",
        subject_key="ABC-123",
        observations=[],
        attempts=[
            _attempt("dmm", "miss", "not_found", day),
            _attempt("hmv", "error", "network", day),
            _attempt("mgstage", "miss", "not_found", 10 * day),
            _attempt("javbus", "clue_mismatch", None, day),
            _attempt("javdb", "miss", "edition_mismatch", day),
        ],
    )
    found = (await load_movie_answers(store, ["ABC-123"]))["ABC-123"]
    assert {site for site, a in found.items() if a.answered(site)} == {"dmm", "mgstage", "javbus", "javdb"}
    assert found["hmv"].error_reason == "network"
    # 老片 60 天, 新片 (发行 90 天内) 与发行日不详 3 天
    assert known_miss_keys(found, "2020-01-01", _NOW) == {"dmm", "mgstage"}
    assert known_miss_keys(found, "2026-12-01", _NOW) == {"dmm"}
    assert known_miss_keys(found, None, _NOW) == {"dmm"}


def test_rule_change_voids_older_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    found = {"dmm": SiteAnswer(miss_at=_NOW - timedelta(days=1), no_at=_NOW - timedelta(days=1))}
    monkeypatch.setitem(answered.ANSWERS_INVALID_BEFORE, "dmm", _NOW)
    assert known_miss_keys(found, "2020-01-01", _NOW) == frozenset()
    assert not found["dmm"].answered("dmm")


class _Crawler:
    def __init__(self, result: MediaMetadata | None) -> None:
        self.calls = 0
        self._result = result

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        if self._result is None:
            raise SourceError(FailureReason.NOT_FOUND)
        return self._result


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._crawlers[name] for name in names if name in self._crawlers}


@pytest.mark.asyncio
async def test_scrape_reuses_a_miss_until_the_user_rescrapes(
    repo: Repository, resource_store: ResourceStore, store: SourcesStore
) -> None:
    good = MediaMetadata(number="ABC-123", title="朝の散歩と夏の約束", release="2018-08-19", runtime=148)
    dmm, hmv = _Crawler(good), _Crawler(None)
    hot = HotSettings(
        scraping=ScrapingConfig.model_validate(
            {
                "content_routes": {ContentType.CENSORED: ["dmm", "hmv"]},
                "content_routes_seen": ScrapingConfig().content_routes_seen,
                "rescue_routes": {ContentType.CENSORED: []},
                "rescue_routes_seen": ScrapingConfig().rescue_routes_seen,
                "site_config": {"hmv": {"on_demand": False}},
            }
        ),
        nfo_import=NfoImportConfig(auto_on_scrape=False),
    )
    handler = ScrapeHandler(
        repo=repo, factory=_Factory({"dmm": dmm, "hmv": hmv}), resource_store=resource_store, pipeline_config=hot
    )
    for _ in range(2):
        assert (await handler.handle(ScrapePayload(number="ABC-123"))).success
    assert (dmm.calls, hmv.calls) == (1, 1)
    assert (await handler.handle(ScrapePayload(number="ABC-123", recheck_misses=True))).success
    assert (dmm.calls, hmv.calls) == (1, 2)


@pytest.mark.asyncio
async def test_rescue_rounds_skip_sites_that_just_said_no(
    repo: Repository, resource_store: ResourceStore, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主流程这次刚答「没有」的站, 剧照 / 封面兜底回合也拿到, 整条刮削里只问一次."""
    seen: dict[str, set[str]] = {}

    async def stills(**kwargs: Any) -> dict[str, str]:
        seen["stills"] = set(kwargs["known_missing"])
        return {}

    async def cover(**kwargs: Any) -> CoverOutcome:
        seen["cover"] = set(kwargs["known_missing"])
        return CoverOutcome()

    async def materialized(posters: list[str], thumbs: list[str], trailers: list[str], *_: Any, **__: Any) -> Any:
        return MaterializedImages(poster_urls=posters, thumb_urls=thumbs, trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.run_stills_round", stills)
    monkeypatch.setattr("amane.handlers.scrape.run_cover_round", cover)
    monkeypatch.setattr("amane.handlers.scrape.materialize_images", materialized)
    good = MediaMetadata(number="ABC-123", title="朝の散歩と夏の約束", release="2018-08-19", runtime=148)
    dmm, hmv = _Crawler(good), _Crawler(None)
    hot = HotSettings(
        scraping=ScrapingConfig.model_validate(
            {
                "content_routes": {ContentType.CENSORED: ["dmm", "hmv"]},
                "content_routes_seen": ScrapingConfig().content_routes_seen,
                "rescue_routes": {ContentType.CENSORED: []},
                "rescue_routes_seen": ScrapingConfig().rescue_routes_seen,
                "site_config": {"hmv": {"on_demand": False}},
            }
        ),
        nfo_import=NfoImportConfig(auto_on_scrape=False),
    )
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"dmm": dmm, "hmv": hmv}),
        resource_store=resource_store,
        pipeline_config=hot,
        web_client=object(),  # type: ignore[arg-type]
    )

    assert (await handler.handle(ScrapePayload(number="ABC-123"))).success

    assert hmv.calls == 1
    assert "hmv" in seen["stills"] and "hmv" in seen["cover"]
