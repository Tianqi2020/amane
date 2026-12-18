"""(fork) 指定详情页网址的校验与刮削时的读取."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.config.manager import SiteConfig
from amane.crawlers.site_roles import builtin_descriptors
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.pinned_urls import check_pinned_url, pinnable_sites, pinned_for_scrape
from amane.parsing.file_info import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_pinned import _PinCrawler
from tests.handlers.test_scrape_stills import NUMBER, _Factory, _film
from tests.media.test_archive_still import web_of
from tests.media.test_stills_round import GoneFirstWeb

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

ROUTE = ["dmm", "r18dev", "javlibrary", "javbus", "javdb", "javstash"]


def test_pinnable_sites_keep_route_order_and_drop_sites_without_pages() -> None:
    assert pinnable_sites([*ROUTE, "local_nfo", "not-a-site"], builtin_descriptors()) == [
        "dmm",
        "javlibrary",
        "javbus",
        "javdb",
    ]


@pytest.mark.parametrize(
    ("site", "url", "override", "error_part"),
    [
        ("javdb", "https://javdb.com/v/abc12", None, None),
        ("javbus", "https://www.javbus.com/MIDV-023", None, None),  # www. 不算不同域名
        ("javbus", "https://javbus.example.org/MIDV-023", "https://javbus.example.org", None),  # 站点设置改写的地址也认
        ("javbus", "  https://www.javbus.com/MIDV-023  ", None, None),
        ("javbus", "https://javdb.com/v/abc12", None, "不是 javbus 的页面"),
        ("javbus", "javbus.com/MIDV-023", None, "http"),
        ("javbus", "ftp://www.javbus.com/x", None, "http"),
        ("javbus", "https://", None, "http"),
        ("r18dev", "https://r18.dev/videos/vod/movies/detail/-/id=midv00023/", None, "没有可直接打开的详情页"),
        ("javstash", "https://javstash.org/scenes/1", None, "没有可直接打开的详情页"),
        ("mgstage", "https://www.mgstage.com/product/product_detail/SIRO-1/", None, "不在这部片"),
        ("nope", "https://nope.example/x", None, "不在这部片"),
    ],
)
def test_check_pinned_url(site: str, url: str, override: str | None, error_part: str | None) -> None:
    error = check_pinned_url(site, url, route=ROUTE, descriptors=builtin_descriptors(), base_url_override=override)
    if error_part is None:
        assert error is None
    else:
        assert error is not None and error_part in error


@pytest.mark.asyncio
async def test_pinned_for_scrape_only_keeps_route_sites(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="PIN-001", content_type=ContentType.CENSORED)
    assert meta.id is not None
    await repo.set_pinned_url(meta.id, "javbus", "https://www.javbus.com/PIN-001")
    await repo.set_pinned_url(meta.id, "mgstage", "https://www.mgstage.com/product/product_detail/PIN-001/")
    assert await pinned_for_scrape(repo, "PIN-001", "", None, ROUTE) == {"javbus": "https://www.javbus.com/PIN-001"}
    assert await pinned_for_scrape(repo, "PIN-002", "", None, ROUTE) == {}  # 没有条目


@pytest.mark.asyncio
async def test_scrape_fetches_pinned_on_demand_site_directly(repo: Repository, resource_store: ResourceStore) -> None:
    """按需站 (javdb): 用户给它指定了详情页后, 重刮时它当点名的站直接取那一页, 不搜索."""
    pin = "https://javdb.com/v/pin01"
    javdb = _PinCrawler(_film(source_url=pin))
    factory = _Factory({"dmm": MockCrawler(_film()), "javbus": MockCrawler(_film()), "javdb": javdb})
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[],
            content_routes={ContentType.CENSORED: ["dmm", "javbus", "javdb"]},
            rescue_routes={ContentType.CENSORED: []},
            site_config={"javdb": SiteConfig(on_demand=True)},
        ),
    )
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, adjudicator=None,
        web_client=web_of(GoneFirstWeb(first_gone=False)),
    )  # fmt: skip

    def payload() -> ScrapePayload:
        return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())

    assert (await handler.handle(payload())).success
    assert javdb.pinned_calls == []  # 没指定时按番号搜索 (按需站第三段按触发条件决定)
    javdb.fetch_calls.clear()

    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.id is not None
    await repo.set_pinned_url(meta.id, "javdb", pin)
    assert (await handler.handle(payload())).success
    assert javdb.pinned_calls == [pin] and javdb.fetch_calls == []
    stored = await repo.get_metadata_by_number(NUMBER, "")
    assert stored is not None and stored.raw["javdb"]["source_url"] == pin
