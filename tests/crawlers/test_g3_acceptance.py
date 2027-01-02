"""(fork) 站点爬虫几条台账 (Q291 / Q339 / Q392 / Q523 / Q532 / Q534) 的验收用例, 只经各来源原有的入口验行为."""

from __future__ import annotations

import gzip
import re
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config import ScrapingConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery, SeriesWork
from amane.crawlers.r18dev.models import R18Product
from amane.crawlers.series_dvd_covers import dvd_cover_candidates
from amane.crawlers.series_facts import WorkKey, work_facts
from amane.crawlers.sites import surugaya
from amane.crawlers.sites.avbase import parse_runtime
from amane.crawlers.sites.avwiki import parse_work_page
from amane.crawlers.sites.deeps import DeepsCrawler
from amane.crawlers.sites.giga import GigaCrawler
from amane.crawlers.sites.hmv import HmvCrawler
from amane.crawlers.sites.official import OfficialCrawler
from amane.crawlers.sites.surugaya import SurugayaCrawler
from amane.enums import SiteName
from amane.net.errors import SourceError
from amane.parsing.file_info import ContentType
from amane.utils.name_key import match_key
from tests.crawlers.test_rescue_wiki_sources import _avwiki_page

FIXTURES = Path(__file__).parent / "fixtures"


def _web(text: str) -> HttpClient:
    web = AsyncMock()
    web.get_text.return_value = text
    return HttpClient(web=web)


# ---- Q523


@pytest.mark.asyncio
async def test_q523_deeps_takes_real_names_and_director() -> None:
    page = (FIXTURES / "deeps" / "dveh-999.html").read_text(encoding="utf-8")
    cast = '<a href="x">架空花子</a><a href="x">仲良しカップル４組</a>'
    page = page.replace('<a href="index.php?w_テスト企画">テスト企画</a>', cast)
    page = page.replace(
        "<th>監督</th>\n                <td>", '<th>監督</th>\n                <td><a href="x">架空太郎</a>'
    )
    result = await DeepsCrawler(_web(page)).fetch(SearchQuery(number="DVEH-999"))
    assert result is not None
    assert [a.name for a in result.actors] == ["架空花子"]
    assert result.directors == ["架空太郎"]


# ---- Q532


def _hmv_page(name: str) -> str:
    return (FIXTURES / "hmv" / name).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_q532_hmv_runtime_from_extra_information(monkeypatch: pytest.MonkeyPatch) -> None:
    page = re.sub(r"収録時間\s*[:：]\s*\d+\s*分", "", _hmv_page("item_mxgs1151.html"))
    row = (
        '<div class="listShort"><div class="left">追加情報</div><span class="separate">:</span>'
        '<div class="right">収録時間: 110分</div></div>'
    )
    at = page.index('<div class="listShort')
    page = page[:at] + row + page[at:]
    crawler = HmvCrawler(HttpClient(web=AsyncMock()))
    monkeypatch.setattr(crawler, "_candidates", AsyncMock(return_value=["https://www.hmv.co.jp/x"]))
    monkeypatch.setattr(crawler, "_get", AsyncMock(return_value=page))
    result = await crawler._fetch(SearchQuery(number="MXGS-1151"))
    assert result is not None and result.runtime == 110


@pytest.mark.asyncio
async def test_q532_surugaya_borrows_cast_from_a_later_product(monkeypatch: pytest.MonkeyPatch) -> None:
    def product(url: str) -> surugaya.Product:
        text = _surugaya_page("SOE-001_detail_331007499")
        found = surugaya.parse_product(text, url)
        assert found is not None
        return found

    first = product("https://www.suruga-ya.jp/product/detail/1")
    later = product("https://www.suruga-ya.jp/product/detail/2")
    first.actors, later.actors, later.release = [], ["架空花子"], "2030-01-01"
    items = surugaya.parse_search(_surugaya_page("SOE-001_search_inStock_cat307"))
    assert items
    crawler = SurugayaCrawler(HttpClient(web=AsyncMock()))
    monkeypatch.setattr(crawler, "_get", AsyncMock(return_value="x"))
    monkeypatch.setattr(surugaya, "parse_search", lambda _text: items)
    monkeypatch.setattr(surugaya, "search_order", lambda found: [[found[0]], [found[0]]])
    monkeypatch.setattr(crawler, "_product", AsyncMock(side_effect=[first, later]))
    query = SearchQuery(
        "SOE-001",
        content_type=ContentType.CENSORED,
        partial_result=AggregatedMetadata(number="SOE-001", release="2008-06-19"),
    )
    result = await crawler.fetch(query)
    assert result is not None
    assert [a.name for a in result.actors] == ["架空花子"]
    assert result.release == first.release


def _surugaya_page(name: str) -> str:
    return gzip.decompress((FIXTURES / "surugaya" / f"{name}.gz").read_bytes()).decode("utf-8")


def test_q532_avwiki_drops_the_cover_of_another_number() -> None:
    page = _avwiki_page("TSTA-100")  # 页面封面是 tsta00123
    result = parse_work_page(page, "https://av-wiki.net/tsta-100/")
    assert result is not None and not result.thumb_urls and not result.poster_urls


def test_q532_avbase_runtime_with_unit() -> None:
    assert parse_runtime("118分") == 118


# ---- Q534


def test_q534_box_drawing_dash_is_the_same_series() -> None:
    assert match_key("再会─偶然") == match_key("再会―偶然")


def test_q534_reissue_entry_does_not_borrow_the_original_runtime() -> None:
    rows = [
        R18Product(
            content_id="1abc00001",
            dvd_id="ABC-001",
            service_code="digital",
            release_date=date(2015, 2, 1),
            runtime_mins=177,
            actresses=[],
        )
    ]
    [fact] = work_facts([WorkKey(1, "1abc00001re", "ABC-001", None)], rows)
    assert fact.runtime_mins is None


# ---- Q291


@pytest.mark.asyncio
async def test_q291_giga_home_page_is_retryable_not_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    crawler = GigaCrawler(client=HttpClient(web=AsyncMock()))
    home = '<div class="thumBox"><a href="/product/index.php?product_id=1"><img alt="OTHER-1"></a></div>'
    monkeypatch.setattr(crawler, "_get_html", AsyncMock(return_value=home))
    with pytest.raises(SourceError):
        await crawler._search(SearchQuery("THPA-17"))


# ---- Q339


def test_q339_avwikidb_is_a_default_rescue_source() -> None:
    routes = ScrapingConfig().rescue_routes[ContentType.CENSORED]
    assert "avwikidb" in [str(site) for site in routes]
    assert ScrapingConfig().site_config[SiteName("avwikidb")].rate_limit == pytest.approx(0.33, abs=0.01)


# ---- Q392


def test_q392_padded_content_id_is_not_a_split_disc() -> None:
    title = "架空の固定タイトル作品は毎回同じ長い題名を使うシリーズ"
    works = [
        SeriesWork(number="SSIS-001", content_id="ssis00001", title=title, cover_url="https://x/ssis00001pl.jpg"),
        SeriesWork(number="SSIS-123", content_id="ssis00123", title=title),
    ]
    assert not any("ssis00001" in url for url in dvd_cover_candidates(works, {}).get("SSIS-123", []))


def test_q392_short_studio_alias_does_not_match_inside_other_names() -> None:
    assert OfficialCrawler._resolve_by_studio("Hibino") == (None, None)
