"""兜底来源 (第三段) 经 ScrapeHandler: 默认有码路由带上它们, 补空字段进库, 丢弃的结果进任务载荷、不进 raw."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import MediaMetadata
from amane.enums import SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"
TITLE = "朝の散歩と夏の約束"


def _film(**kw: object) -> MediaMetadata:
    base = {"number": NUMBER, "title": TITLE, "release": "2018-08-19", "runtime": 148, "actors": ["試験花子"]}
    return MediaMetadata.model_validate({**base, **kw})


class _Crawler:
    def __init__(self, result: MediaMetadata | None) -> None:
        self._result = result
        self.calls = 0

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        return self._result


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self.crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {name: crawler for name, crawler in self.crawlers.items() if name in set(names)}


def _handler(repo: Repository, resource_store: ResourceStore, factory: _Factory) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False)),
        adjudicator=None,
    )


def _payload() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())


def test_default_censored_route_ends_with_the_fallback_sources() -> None:
    route = HotSettings().scraping.content_routes[ContentType.CENSORED]
    assert route[-2:] == [SiteName.WAYBACK_DMM, SiteName.WAYBACK_OFFICIAL]
    # 兜底来源默认直连, 每 4 秒一次.
    config = HotSettings().scraping.site_config[SiteName.WAYBACK_DMM]
    assert config.use_proxy is False and config.rate_limit == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_fallback_fills_empty_fields_and_is_stored_in_raw(
    repo: Repository, resource_store: ResourceStore
) -> None:
    archived = _film(plot="存档里的あらすじ", extrafanart=["http://wb/e1.jpg"])
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": _Crawler(archived)})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True and result.result is not None
    assert result.result.field_sources["plot"] == "wayback_dmm"
    assert result.result.field_sources["title"] == "javdb"
    assert result.result.excluded_sources == []
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.plot == "存档里的あらすじ"
    assert "wayback_dmm" in meta.raw
    assert meta.extrafanart_urls == {"wayback_dmm": ["http://wb/e1.jpg"]}


@pytest.mark.asyncio
async def test_different_film_is_reported_not_stored(repo: Repository, resource_store: ResourceStore) -> None:
    other = _film(release="2013-02-01", runtime=90, actors=["別人"], plot="別の片のあらすじ")
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": _Crawler(other)})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True and result.result is not None
    assert [(e.site, e.reason, e.needs_review) for e in result.result.excluded_sources] == [
        ("wayback_dmm", "fallback_conflict", False)
    ]
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.plot is None
    assert "wayback_dmm" not in meta.raw


@pytest.mark.asyncio
async def test_no_request_when_nothing_is_missing(repo: Repository, resource_store: ResourceStore) -> None:
    full = _film(plot="あらすじ", poster_urls=["http://dmm/p.jpg"], thumb_urls=["http://dmm/t.jpg"], extrafanart=["e"])
    fallback = _Crawler(_film(plot="x"))
    factory = _Factory({"dmm": _Crawler(full), "javdb": _Crawler(_film()), "wayback_dmm": fallback})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True
    assert fallback.calls == 0
