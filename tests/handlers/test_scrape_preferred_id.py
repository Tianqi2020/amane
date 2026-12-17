"""日常刮削把库里已核实的 content_id 交给来源 (``SearchQuery.preferred_ids``): 同一条目 (番号 + variant) 的快照, 不串条目."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"
DMM_URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=abc00123/"


class Site:
    name = SiteName.JAVDB

    def __init__(self, year: int = 2015) -> None:
        self.year = year
        self.queries: list[SearchQuery] = []

    async def fetch(self, query: SearchQuery, options: Any = None) -> MediaMetadata | None:
        self.queries.append(query)
        return MediaMetadata.model_validate({"number": NUMBER, "title": "t", "release": f"{self.year}-05-05"})


class Factory:
    def __init__(self, site: Site) -> None:
        self._site = site

    async def get_crawlers(self, names: Any) -> dict[str, Any]:
        return {n: self._site for n in names if n == "javdb"}


def _raw(cid: str, url: str) -> dict[str, dict[str, Any]]:
    return {
        "r18dev:jp": {"number": NUMBER, "external_id": cid, "release": "2015-05-05"},
        "dmm": {"number": NUMBER, "external_id": url, "release": "2015-05-05"},
    }


async def _scrape(repo: Repository, store: ResourceStore, year: int = 2015, **kwargs: Any) -> Site:
    site = Site(year)
    config = HotSettings(scraping=ScrapingConfig(content_routes={ContentType.CENSORED: [SiteName.JAVDB]}))
    handler = ScrapeHandler(repo=repo, factory=Factory(site), resource_store=store, pipeline_config=config)
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, **kwargs))
    assert result.success, result.error
    return site


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("fresh_sites", "expected"),
    [
        ([], {"dmm": "abc00123", "r18dev": "abc00123"}),
        (["javdb", "dmm"], {"r18dev": "abc00123"}),  # 点名强制重刮的站不用它的编号 (javdb 同时点名, 好让这次真的请求它)
    ],
)
async def test_verified_ids_of_the_entry_reach_the_query(
    repo: Repository, resource_store: ResourceStore, fresh_sites: list[str], expected: dict[str, str]
) -> None:
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL))
    site = await _scrape(repo, resource_store, fresh_sites=fresh_sites)
    assert site.queries[0].preferred_ids == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_unverified_or_unknown_entries_get_no_preference(repo: Repository, resource_store: ResourceStore) -> None:
    # 没有这部片: 没有偏好
    assert (await _scrape(repo, resource_store)).queries[0].preferred_ids is None
    # 两个来源指向不同商品: 没有多源一致, 也没有身份核对记录
    await repo.upsert_metadata(NUMBER, title="库里", raw=_raw("abc00123", DMM_URL.replace("abc00123", "h_918abc123")))
    assert (await _scrape(repo, resource_store)).queries[0].preferred_ids is None


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_entries_do_not_share_ids(repo: Repository, resource_store: ResourceStore) -> None:
    """主条目有已核实的编号; 刮的是 2009 年那个兄弟条目 (没有自己的快照): 不借用主条目的编号."""
    await repo.upsert_metadata(NUMBER, title="主条目", raw=_raw("abc00123", DMM_URL))
    await repo.upsert_metadata(NUMBER, variant="2009", title="拆出的条目")
    site = await _scrape(repo, resource_store, variant="2009", year=2009)
    assert site.queries[0].preferred_ids is None
