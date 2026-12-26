"""同号多部片 (BUG-023 / BUG-004): DMM 按文件时长等证据挑片, 旧 NFO 只作旁证, 挑不出就不写入."""

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.crawlers.same_number import undecided_scope
from amane.crawlers.sites.dmm import DmmCrawler, _is_split_cid

_BUGSERIES = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=bug00023/"  # 奉行 2008, 120 分
_GOLDBUG = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=h_918bug023/"  # ゴールドバグ 2018, 131 分


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _film(runtime: int, studio: str, release: str, title: str, actor: str) -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": "BUG-023",
            "title": title,
            "runtime": runtime,
            "studio": studio,
            "release": release,
            "actors": [actor],
        }
    )


_PAGES = {
    _BUGSERIES: _film(120, "奉行", "2008-03-01", "奉行の作品", "別人花子"),
    _GOLDBUG: _film(131, "ゴールドバグ", "2018-12-21", "バミューダの作品", "ひなた澪"),
}


def _crawler(urls: list[str]) -> tuple[DmmCrawler, list[str]]:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))
    scraped: list[str] = []

    async def search(_query: SearchQuery) -> list[str]:
        return urls

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        scraped.append(url)
        return _PAGES.get(url)

    crawler._search_urls = search  # type: ignore[method-assign]
    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler, scraped


@pytest.mark.parametrize(
    ("url", "split"),
    [
        ("https://x/detail/=/cid=h_918bug023/", False),
        ("https://x/detail/=/cid=118abp937/", False),
        ("https://x/detail/=/?id=h_918bug023", False),
        ("https://x/detail/=/cid=1sgki00010c/", True),
        ("https://x/detail/=/cid=118abp00937bod/", True),
        ("https://x/detail/=/?id=1sgki00010c", True),
    ],
)
def test_split_cid_is_judged_after_stripping_the_store_prefix(url: str, split: bool) -> None:
    assert _is_split_cid(url) is split


@pytest.mark.asyncio
async def test_bug023_picks_the_film_matching_file_duration_not_the_first_in_tolerance() -> None:
    """文件 130.2 分: 奉行 120 分与ゴールドバグ 131 分都在容差内, 排在最前的是奉行. 片长分得开 (0.8 对 10.2 分): 选 h_918."""
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(130.2)))
    assert meta is not None and meta.runtime == 131 and meta.studio == "ゴールドバグ"


@pytest.mark.asyncio
async def test_two_films_in_tolerance_without_evidence_is_undecided_and_not_written() -> None:
    """文件 125.5 分: 120 与 131 分都在容差内、差 5.5 与 5.5 分, 片长分不开, 没有别的线索: 不猜, 不写入."""
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    assert await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(125.5))) is None


@pytest.mark.asyncio
async def test_path_clue_decides_between_close_films() -> None:
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    query = SearchQuery("BUG-023", file_path="S:/ゴールドバグ/BUG-023.mp4", file_duration=_file(125.5))
    meta = await crawler.fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"


_SPECIAL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1bug00023v/"  # 同号特典版, 170 分


@pytest.mark.asyncio
async def test_suffixed_cid_stays_a_candidate_and_is_picked_when_the_file_matches_it() -> None:
    """带特典 / 分割后缀的同号 cid 与 _selection_key 同口径: 不被排除, 排在普通版之后; 文件片长只与它吻合时选它."""
    _PAGES[_SPECIAL] = _film(170, "奉行", "2008-03-01", "奉行の特典版", "別人花子")
    try:
        crawler, scraped = _crawler([_BUGSERIES, _SPECIAL])
        meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(170)))
        assert meta is not None and meta.runtime == 170 and _SPECIAL in scraped
        # 文件与普通版吻合: 仍选普通版 (特典版排在后面, 不抢).
        crawler, _ = _crawler([_SPECIAL, _BUGSERIES])
        meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(120)))
        assert meta is not None and meta.runtime == 120
    finally:
        _PAGES.pop(_SPECIAL, None)


_MIRROR_A = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=24qbd001/"
_MIRROR_B = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=h_100qbd001/"
_DIGITAL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=qbd00001/"


def _mirror_crawler(urls: list[str], pages: dict[str, MediaMetadata]) -> DmmCrawler:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))

    async def search(_query: SearchQuery) -> list[str]:
        return urls

    async def cids(_number: str) -> list[str]:
        return ["24qbd001", "h_100qbd001"]

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        return pages.get(url)

    crawler._search_urls = search  # type: ignore[method-assign]
    crawler._r18_mono_cids = cids  # type: ignore[method-assign]
    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler


def _two_mirror_pages(first: int, second: int) -> dict[str, MediaMetadata]:
    return {
        _MIRROR_A: _film(first, "甲社", "2008-03-01", "甲の作品", "別人花子"),
        _MIRROR_B: _film(second, "乙社", "2018-12-21", "乙の作品", "ひなた澪"),
    }


@pytest.mark.asyncio
async def test_search_miss_picks_the_mirror_mono_page_by_file_duration() -> None:
    """检索无结果按镜像直开通販页: 两个都打得开时按片长挑, 不是第一个打得开的."""
    crawler = _mirror_crawler([], _two_mirror_pages(120, 160))
    meta = await crawler.fetch(SearchQuery("QBD-001", file_duration=_file(160)))
    assert meta is not None and meta.studio == "乙社"


@pytest.mark.asyncio
async def test_search_miss_with_two_indistinct_mirror_pages_is_undecided() -> None:
    crawler = _mirror_crawler([], _two_mirror_pages(120, 131))
    with undecided_scope() as notes:
        assert await crawler.fetch(SearchQuery("QBD-001", file_duration=_file(125.5))) is None
    assert len(notes) == 1


@pytest.mark.asyncio
async def test_search_miss_without_file_duration_keeps_the_first_openable_page() -> None:
    crawler = _mirror_crawler([], _two_mirror_pages(120, 160))
    meta = await crawler.fetch(SearchQuery("QBD-001"))
    assert meta is not None and meta.studio == "甲社"


@pytest.mark.asyncio
async def test_missing_physical_page_is_picked_by_evidence_not_the_first_in_tolerance() -> None:
    """配信页片长与文件差很远, 补找实体页: 两页都在容差内时取分得开的最接近者."""
    pages = _two_mirror_pages(155, 161)
    pages[_MIRROR_A] = pages[_MIRROR_A].model_copy(update={"runtime": 150})
    pages[_DIGITAL] = _film(40, "丙社", "2019-01-01", "配信の短縮版", "別人花子")
    crawler = _mirror_crawler([_DIGITAL], pages)
    meta = await crawler.fetch(SearchQuery("QBD-001", file_duration=_file(161)))
    assert meta is not None and meta.studio == "乙社"


@pytest.mark.asyncio
async def test_missing_physical_page_undecided_writes_nothing() -> None:
    pages = _two_mirror_pages(158, 164)
    pages[_DIGITAL] = _film(40, "丙社", "2019-01-01", "配信の短縮版", "別人花子")
    crawler = _mirror_crawler([_DIGITAL], pages)
    with undecided_scope() as notes:
        assert await crawler.fetch(SearchQuery("QBD-001", file_duration=_file(161))) is None
    assert len(notes) == 1
