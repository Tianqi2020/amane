"""网页存档里的片商官网旧页: 官网域名映射复用、KMP 前缀表与网址、两种页面的解析与品番核对."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.aggregate import AggregatedMetadata
from amane.config import SiteConfig
from amane.crawlers import archive
from amane.crawlers.http import HttpClient
from amane.crawlers.kmp_prefix_data import KMP_PREFIXES
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.official import MANUFACTURER_SERIES
from amane.crawlers.sites.wayback_official import WaybackOfficialCrawler, kmp_url, parse_kmp_page
from amane.net.errors import FailureReason, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

FIXTURES = Path(__file__).parent / "fixtures"
WILL_URL = "https://s1s1s1.com/works/detail/tsta123"
KMP_URL = "https://www.km-produce.com/works/tstk-123"


def _will_page() -> str:
    return (FIXTURES / "wayback_official_will_min.html").read_text(encoding="utf-8")


def _kmp_page() -> str:
    return (FIXTURES / "wayback_kmp_work_min.html").read_text(encoding="utf-8")


def _web(page: bytes = b"", cdx: list[str] | None = None) -> AsyncMock:
    """CDX 查询答一行 (``cdx`` 给出每次查询的应答), 其余网址答 ``page``."""
    answers = None if cdx is None else iter(cdx)
    web = AsyncMock()

    async def get_bytes(url: str, **_: object) -> bytes:
        if url.startswith(archive.CDX_ENDPOINT):
            return (_row("20230101000000") if answers is None else next(answers)).encode()
        return page

    web.get_bytes.side_effect = get_bytes
    return web


def _row(timestamp: str) -> str:
    return f"{timestamp} 200 20000\n"


def _crawler(web: AsyncMock, config: SiteConfig | None = None) -> WaybackOfficialCrawler:
    return WaybackOfficialCrawler(client=HttpClient(web=web), config=config)


@pytest.fixture(autouse=True)
def _no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)


class TestKmp:
    def test_table_is_nonempty_uppercase_letters(self) -> None:
        assert len(KMP_PREFIXES) > 50
        assert all(p.isalpha() and p.isupper() for p in KMP_PREFIXES)
        assert {"MKMP", "VRKM", "KMVR"} <= KMP_PREFIXES

    @pytest.mark.parametrize(
        ("number", "url"),
        [
            ("MKMP-744", "https://www.km-produce.com/works/mkmp-744"),
            ("mkmp744", "https://www.km-produce.com/works/mkmp-744"),
            ("VRKM-45", "https://www.km-produce.com/works/vrkm-045"),
            ("VRKM-01329", "https://www.km-produce.com/works/vrkm-1329"),
            ("no number", None),
        ],
    )
    def test_kmp_url(self, number: str, url: str | None) -> None:
        assert kmp_url(number) == url

    def test_parse_fields(self) -> None:
        meta = parse_kmp_page(_kmp_page(), KMP_URL)
        assert meta is not None
        assert meta.number == "TSTK-123"
        assert meta.title == "テスト作品 はじめての散歩スペシャル"
        assert [a.name for a in meta.actors] == ["試験花子"]
        assert meta.directors == ["監督 太郎"]
        assert meta.publisher == "テストレーベル"
        assert meta.tags == ["ドラマ", "単体作品"]
        assert meta.release == "2026-08-11" and meta.release_physical == "2026-08-11"
        assert meta.runtime == 130
        assert meta.thumb_urls == ["https://www.km-produce.com/img/title1/tstk-123.jpg"]
        assert meta.extrafanart == []  # 注释掉的剧照块不读
        assert meta.plot == "【テスト】あらすじの一行目。\nあらすじの二行目。"  # 著作权行不进简介

    def test_number_mismatch_is_rejected(self) -> None:
        assert parse_kmp_page(_kmp_page(), "https://www.km-produce.com/works/tstk-124") is None

    def test_page_without_number_is_rejected(self) -> None:
        assert parse_kmp_page("<html><body><h1>404</h1></body></html>", KMP_URL) is None


class TestRouting:
    def test_profile(self) -> None:
        profile = WaybackOfficialCrawler.profile()
        assert SourceTrait.RESCUE in profile.traits
        assert profile.base_url == "https://web.archive.org"

    def test_will_series_resolves_through_the_official_mapping(self) -> None:
        crawler = _crawler(AsyncMock())
        prefix = MANUFACTURER_SERIES[next(iter(MANUFACTURER_SERIES))][0].upper()
        query = SearchQuery(f"{prefix}-123")
        assert crawler.accepts(query)
        assert crawler._original_url(SearchQuery("SSIS-007")) == "https://s1s1s1.com/works/detail/ssis007"

    def test_studio_alias_from_partial_result(self) -> None:
        crawler = _crawler(AsyncMock())
        bare = SearchQuery("ZZZZ-123")
        assert not crawler.accepts(bare)
        with_studio = SearchQuery(
            "ZZZZ-123", partial_result=AggregatedMetadata(number="ZZZZ-123", studio="S1 NO.1 STYLE")
        )
        assert crawler._original_url(with_studio) == "https://s1s1s1.com/works/detail/zzzz123"

    def test_kmp_prefix_and_extra_prefix(self) -> None:
        crawler = _crawler(AsyncMock())
        assert crawler._original_url(SearchQuery("MKMP-744")) == "https://www.km-produce.com/works/mkmp-744"
        assert not crawler.accepts(SearchQuery("QQQQ-001"))
        with_extra = _crawler(AsyncMock(), SiteConfig(extra_number_prefixes=["QQQQ"]))
        assert with_extra._original_url(SearchQuery("QQQQ-001")) == "https://www.km-produce.com/works/qqqq-001"

    def test_only_censored_or_untyped(self) -> None:
        crawler = _crawler(AsyncMock())
        assert crawler.accepts(SearchQuery("SSIS-007", content_type=ContentType.CENSORED))
        assert not crawler.accepts(SearchQuery("SSIS-007", content_type=ContentType.UNCENSORED))


class TestFetch:
    @pytest.mark.asyncio
    async def test_will_page_one_lookup_one_fetch(self) -> None:
        web = _web(_will_page().encode())
        meta = await _crawler(web).fetch(
            SearchQuery("TSTA-123", partial_result=AggregatedMetadata(number="TSTA-123", studio="S1"))
        )
        assert meta is not None
        assert meta.title == "テストの一日"
        assert meta.release == "2021-03-07"
        assert meta.runtime == 120
        assert [a.name for a in meta.actors] == ["試験花子"]
        assert meta.directors == ["監督 太郎"]
        assert meta.plot == "テスト用のあらすじ一行目。\nテスト用のあらすじ二行目。"
        assert meta.thumb_urls == ["https://cdn.example.invalid/image/tst/cover.jpeg"]
        assert len(meta.extrafanart) == 2
        assert web.get_bytes.await_count == 2  # 一次查询 + 一次取页
        assert web.get_bytes.call_args.args[0] == f"https://web.archive.org/web/20230101000000id_/{WILL_URL}"
        assert meta.source_url == f"https://web.archive.org/web/20230101000000/{WILL_URL}"
        assert meta.archive is not None
        assert (meta.archive.service, meta.archive.original_url) == ("wayback", WILL_URL)
        assert meta.archive.archived_at == "2023-01-01T00:00:00Z"

    @pytest.mark.asyncio
    async def test_kmp_page(self) -> None:
        web = _web(_kmp_page().encode())
        crawler = _crawler(web, SiteConfig(extra_number_prefixes=["TSTK"]))
        meta = await crawler.fetch(SearchQuery("TSTK-123"))
        assert meta is not None and meta.number == "TSTK-123"
        assert web.get_bytes.call_args.args[0].endswith(f"id_/{KMP_URL}")
        assert meta.archive is not None and meta.archive.url.endswith(f"/web/20230101000000/{KMP_URL}")

    @pytest.mark.asyncio
    async def test_wrong_product_number_on_the_page_is_rejected(self) -> None:
        web = _web(_will_page().replace("TSTA123", "TSTA999").encode())
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(
                SearchQuery("TSTA-123", partial_result=AggregatedMetadata(number="TSTA-123", studio="S1"))
            )
        assert info.value.reason is FailureReason.NOT_FOUND

    @pytest.mark.asyncio
    async def test_soft_404_page_is_rejected(self) -> None:
        web = _web(b"<html><head><title>404 | official</title></head><body>not found</body></html>")
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("SSIS-007"))
        assert info.value.reason is FailureReason.NOT_FOUND

    @pytest.mark.asyncio
    async def test_newer_404_captures_do_not_hide_an_older_good_page(self) -> None:
        gone = b"<html><head><title>404 | official</title></head><body>not found</body></html>"
        web = AsyncMock()
        cdx = "".join(_row(f"20{year}0101000000") for year in (19, 24, 25))
        web.get_bytes.side_effect = [cdx.encode(), gone, gone, _will_page().encode()]
        meta = await _crawler(web).fetch(
            SearchQuery("TSTA-123", partial_result=AggregatedMetadata(number="TSTA-123", studio="S1"))
        )
        assert meta is not None and meta.source_url == f"https://web.archive.org/web/20190101000000/{WILL_URL}"
        assert web.get_bytes.await_count == 4

    @pytest.mark.asyncio
    async def test_snapshot_tries_are_capped(self) -> None:
        web = AsyncMock()
        cdx = "".join(_row(f"20{year}0101000000") for year in range(15, 25))
        web.get_bytes.side_effect = [cdx.encode(), *([b"<html></html>"] * 10)]
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(
                SearchQuery("TSTA-123", partial_result=AggregatedMetadata(number="TSTA-123", studio="S1"))
            )
        assert info.value.reason is FailureReason.NOT_FOUND
        assert web.get_bytes.await_count == 1 + 4

    @pytest.mark.asyncio
    async def test_no_snapshot_means_no_page_request(self) -> None:
        web = _web(cdx=[""])
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("SSIS-007"))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert web.get_bytes.await_count == 1  # 只有查询, 没有取页


@pytest.mark.asyncio
async def test_m3_archived_official_page_is_captured() -> None:
    from amane.crawlers.http import collect_details

    web = _web(_will_page().encode())
    with collect_details() as capture:
        meta = await _crawler(web).fetch(
            SearchQuery("TSTA-123", partial_result=AggregatedMetadata(number="TSTA-123", studio="S1"))
        )
    assert meta is not None
    assert [p.url for p in capture.pages] == [f"https://web.archive.org/web/20230101000000id_/{WILL_URL}"]
    assert capture.pages[0].body == _will_page().encode()
