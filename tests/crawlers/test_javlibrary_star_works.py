"""(fork, Q563) JavLibrary 演员作品表的只读抓取 (假页面; 结构照公开页面推断, 未用真实页面核对)."""

import pytest

from amane.crawlers.sites.javlibrary import JavLibraryCrawler

pytestmark = pytest.mark.asyncio

_SEARCH = '<div class="video"><a href="./?v=javaaa" title="ABC-001 x"><div class="id">ABC-001</div></a></div>'
_DETAIL = (
    '<div id="video_id"><table><tr><td class="text">ABC-001</td></tr></table></div>'
    '<span class="cast"><span class="star"><a href="vl_star.php?s=ab1">女優丙</a></span></span>'
)


def _works(numbers: list[str], more: str = "") -> str:
    items = "".join(f'<div class="video"><a href="./?v=x"><div class="id">{n}</div></a></div>' for n in numbers)
    link = f'<a class="page next" href="{more}">&gt;</a>' if more else ""
    return items + link


class _Client:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def login_circuit_open(self) -> bool:
        return False

    async def get_html(self, url: str, **kwargs: object) -> str:
        self.urls.append(url)
        if "vl_searchbyid" in url:
            return _SEARCH
        if "vl_star" not in url:
            return _DETAIL
        if "page=2" in url:
            return _works(["DEF-002"])
        return _works(["ABC-001"], "vl_star.php?&mode=2&s=ab1&page=2")


async def test_q563_star_works_follows_the_cast_link_and_pages() -> None:
    client = _Client()
    crawler = JavLibraryCrawler(client)  # type: ignore[arg-type]
    found = await crawler.star_works("ABC-001", ["女優丙"])
    assert found is not None
    assert found.numbers == ("ABC-001", "DEF-002") and found.complete
    assert client.urls[2].endswith("/cn/vl_star.php?s=ab1&mode=2")


async def test_q563_star_works_is_unknown_when_the_film_page_does_not_name_her() -> None:
    crawler = JavLibraryCrawler(_Client())  # type: ignore[arg-type]
    assert await crawler.star_works("ABC-001", ["別人"]) is None
