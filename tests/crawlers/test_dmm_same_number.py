"""同号多部片 (BUG-023 / BUG-004): DMM 按文件时长等证据挑片, 旧 NFO 只作旁证, 挑不出就不写入."""

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, MediaMetadata, SearchHint, SearchQuery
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
async def test_old_nfo_alone_does_not_decide() -> None:
    """旧 NFO (弱线索) 指向ゴールドバグ, 但片长上更接近奉行: 旧 NFO 单独不算数, 不选."""
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    hint = SearchHint(year=2018, studio="ゴールドバグ", weak=True)
    assert await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(124.0), hint=hint)) is None


@pytest.mark.asyncio
async def test_old_nfo_corroborated_by_closest_duration_is_accepted() -> None:
    """文件 126.5 分: 131 分的片长最接近 (4.5 对 6.5), 旧 NFO 也指向它: 互相印证, 选它."""
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    hint = SearchHint(year=2018, studio="ゴールドバグ", weak=True)
    meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(126.5), hint=hint))
    assert meta is not None and meta.runtime == 131


@pytest.mark.asyncio
async def test_path_clue_decides_between_close_films() -> None:
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    query = SearchQuery("BUG-023", file_path="S:/ゴールドバグ/BUG-023.mp4", file_duration=_file(125.5))
    meta = await crawler.fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"


@pytest.mark.asyncio
async def test_weak_hint_is_not_used_to_pick_a_page_without_file_duration() -> None:
    crawler, _ = _crawler([_BUGSERIES, _GOLDBUG])
    meta = await crawler.fetch(SearchQuery("BUG-023", hint=SearchHint(year=2018, weak=True)))
    assert meta is not None and meta.studio == "奉行"  # 照搜索排序, 旧 NFO 单独不决定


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
