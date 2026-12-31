"""(fork) MGStage 系列一览: 检索结果页解析与翻页. 页面用夹具与拼出的最小页, 不联网."""

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from amane.crawlers.sites.mgstage import MGStageCrawler
from amane.crawlers.sites.mgstage_series import PAGE_SIZE, fetch_series_works, parse_series_page, series_url
from amane.net.errors import RequestError

FIXTURE = Path(__file__).parent / "fixtures" / "mgstage_series_page.html"
BASE = "https://www.mgstage.com"


def _page(numbers: list[str], total: int | None) -> str:
    """最小检索结果页: 每项只有详情链接与标题."""
    head = f'<p class="search_text">{total:,}タイトル中 1～120タイトル</p>' if total is not None else ""
    items = "".join(
        f'<li class="product_list_item"><h5><a href="/product/product_detail/{n}/"></a></h5>'
        f'<a href="/product/product_detail/{n}/" class="title">作品 {n}</a></li>'
        for n in numbers
    )
    return f'<html><body>{head}<ul class="product_list">{items}</ul></body></html>'


def _crawler(pages: dict[int, str | Exception]) -> tuple[MGStageCrawler, AsyncMock]:
    async def get_html(url: str, **_kwargs: object) -> str:
        page = int(url.rsplit("page=", 1)[1])
        found = pages.get(page, _page([], None))
        if isinstance(found, Exception):
            raise found
        return found

    crawler = MagicMock()
    crawler.base_url = BASE
    crawler.cookies = {"adc": "1"}
    crawler.client.get_html = AsyncMock(side_effect=get_html)
    return cast("MGStageCrawler", crawler), crawler.client.get_html


def test_parse_fixture() -> None:
    """番号取详情链接 (大写, 同番号只留第一条), 封面取 pb_e, 剧照取 cap_e; 没有作品链接的格子跳过."""
    page = parse_series_page(FIXTURE.read_text(encoding="utf-8"))

    assert page.total == 1368
    assert [(w.number, w.title, w.actors) for w in page.works] == [
        ("224TEST-025", "作品名サンプル 一", ["出演者A"]),
        ("TEST-024", "作品名サンプル 二", ["出演者B", "出演者C"]),
    ]
    first, second = page.works
    assert first.cover_url == "https://image.mgstage.com/images/test/224test/025/pb_e_224test-025.jpg"
    assert first.still_sets == [
        [
            "https://image.mgstage.com/images/test/224test/025/cap_e_0_224test-025.jpg",
            "https://image.mgstage.com/images/test/224test/025/cap_e_1_224test-025.jpg",
        ]
    ]
    assert (second.cover_url, second.still_sets, second.release) == (None, [], None)


@pytest.mark.parametrize(
    ("text", "total", "numbers"),
    [
        (_page([], None), None, []),  # 系列不存在: 没有总数行也没有作品
        (_page(["AB-001"], 1), 1, ["AB-001"]),
        ("<html><body>メンテナンス中</body></html>", None, []),
        ("", None, []),
    ],
)
def test_parse_edge_pages(text: str, total: int | None, numbers: list[str]) -> None:
    page = parse_series_page(text)
    assert page.total == total
    assert [w.number for w in page.works] == numbers


def test_series_url_encodes_key() -> None:
    url = series_url(BASE, "系列名 & 記号_0", 2)
    assert url.startswith(f"{BASE}/search/cSearch.php?series[]=%E7%B3%BB")
    assert "%20%26%20" in url and f"list_cnt={PAGE_SIZE}" in url and url.endswith("&page=2")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("pages", "max_pages", "expected", "requests"),
    [
        # 按第一页的总数翻页: 121 部 = 2 页.
        ({1: _page([f"AB-{i:03d}" for i in range(120)], 121), 2: _page(["AB-120"], 121)}, 30, 121, 2),
        # 总数写多了: 第 2 页一部都没有就停.
        ({1: _page(["AB-001"], 500)}, 30, 1, 2),
        # 翻页翻回已见过的作品 (站点忽略页码): 不重复收, 停下.
        ({1: _page(["AB-001"], 500), 2: _page(["AB-001"], 500)}, 30, 1, 2),
        # 页数上限.
        ({i: _page([f"AB-{i:03d}"], 5000) for i in range(1, 10)}, 3, 3, 3),
        # 系列不存在.
        ({1: _page([], None)}, 30, 0, 1),
    ],
)
async def test_fetch_pages(pages: dict[int, str | Exception], max_pages: int, expected: int, requests: int) -> None:
    crawler, get_html = _crawler(pages)

    works = await fetch_series_works(crawler, "系列名_0", max_pages=max_pages)

    assert len(works) == expected
    assert get_html.await_count == requests
    assert all(call.kwargs["cookies"] == {"adc": "1"} for call in get_html.await_args_list)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("total", "truncated"), [(5000, True), (360, False)], ids=["超过上限", "刚好取完"])
async def test_page_cap_is_logged(total: int, truncated: bool) -> None:
    """到翻页上限还没取全要记下来."""
    crawler, _ = _crawler({i: _page([f"AB-{i:03d}"], total) for i in range(1, 4)})

    with capture_logs() as logs:
        await fetch_series_works(crawler, "系列名_0", max_pages=3)

    assert any(e["event"] == "mgstage series truncated" for e in logs) is truncated


@pytest.mark.asyncio(loop_scope="function")
async def test_fetch_propagates_request_error() -> None:
    """请求失败抛给调用方 (算作这次 MGStage 失败), 不当作系列为空."""
    crawler, _ = _crawler({1: _page(["AB-001"], 200), 2: RequestError(f"{BASE}/search", "timeout")})

    with pytest.raises(RequestError):
        await fetch_series_works(crawler, "系列名_0")
