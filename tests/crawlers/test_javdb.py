"""JavDB 评分与评分人数解析. 页面无法在线核实, 文本形态按两种界面语言自造."""

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.sites.javdb import JavDBCrawler


def _page(score_text: str | None) -> str:
    score = f'<span class="score-stars"><i class="icon"></i></span>{score_text}' if score_text is not None else ""
    return (
        '<a class="button is-white copy-to-clipboard" data-clipboard-text="SONE-308">copy</a>'
        '<h2 class="title is-4"><strong class="current-title">T</strong></h2>'
        f'<div class="panel-block">{score}</div>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("score_text", "expected"),
    [
        (" 4.47分, 由1074人評價", (4.47, 1074)),
        (" 4.47, by 1074 users", (4.47, 1074)),
        (" 4.47分, 由1,074人評價", (4.47, 1074)),
        (" 4.47, by 1 user", (4.47, 1)),
        (" 4.47分, 由0人評價", (4.47, None)),
        (" 4.47分", (4.47, None)),
        (" 4.47分, 由人評價", (4.47, None)),
        (" 4.47, by many users", (4.47, None)),
        ("", (None, None)),
        (None, (None, None)),
    ],
    ids=[
        "zh",
        "en",
        "zh_thousands",
        "en_singular",
        "zero_count",
        "no_count",
        "zh_missing_digits",
        "en_non_numeric",
        "empty_text",
        "no_score_node",
    ],
)
async def test_score_and_count(score_text: str | None, expected: tuple[float | None, int | None]) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _page(score_text)
    meta = await JavDBCrawler(client)._scrape("https://javdb.com/v/abc")
    assert meta is not None
    assert (meta.score, meta.score_count) == expected


@pytest.mark.asyncio
async def test_extrafanart_drops_pathless_image_host_urls() -> None:
    """Q206: tile-item 链接只有图床根地址时不收进剧照."""
    page = _page(None) + (
        "<div class='tile-images preview-images'>"
        "<a class='tile-item' href='https://c0.jdbstatic.com/'></a>"
        "<a class='tile-item' href='https://c0.jdbstatic.com/samples/ab/abc_1.jpg'></a>"
        "<a class='tile-item' href='https://c0.jdbstatic.com'></a>"
        "</div>"
    )
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = page
    meta = await JavDBCrawler(client)._scrape("https://javdb.com/v/abc")
    assert meta is not None
    assert meta.extrafanart == ["https://c0.jdbstatic.com/samples/ab/abc_1.jpg"]
