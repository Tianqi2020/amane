"""(fork) DMM 通販 (DVD / ブルーレイ) 柜台的系列: 商品页上的系列 ID 与系列商品一览.

配信柜台没把作品挂进系列 (GraphQL 的 ``series`` 为空) 而通販页挂了的系列只能从这里取; 系列 ID 与配信、r18.dev 同一套.
一览页不给发售日与剧照, 作品行只有商品编号、标题、封面与演员; 番号换算与同号合并由调用方做 (``DmmCrawler.mono_series_works``).
"""

import re

from parsel import Selector
from pydantic import BaseModel, Field

from ..models import SeriesRef
from ..parsing import extract_text

MONO_BASE_URL = "https://www.dmm.co.jp/mono/dvd/-"
MONO_SERIES_PAGE_SIZE = 120
"""一览页每页的商品数 (站方固定)."""
MONO_SERIES_MAX_PAGES = 20
"""一个系列最多翻几页; 超出的部分不取, 免得页码解析出错时一直翻."""

_SERIES_ID = re.compile(r"article=series/id=(\d+)")
_CONTENT_ID = re.compile(r"cid=([a-z0-9_]+)")
_TOTAL = re.compile(r"(\d+)\s*タイトル中")
_FORMAT_TAILS = re.compile(r"(?:\s*（(?:ブルーレイディスク|BOD|DOD)）)+$")
"""蓝光与按需刻录商品的标题尾注; 同一部片的 DVD 行没有, 去掉后各行标题一致."""
_TRUNCATED = ("...", "…")

# 商品页的「シリーズ」链接: 新版 dl 布局在前, 旧版 table 布局在后 (同 ``DmmCrawler._scrape_mono`` 的选择器顺序).
_SERIES_LINK_XPATHS = (
    "//*[@id='multi-column']//dt[contains(text(),'シリーズ')]/following-sibling::dd[1]//a/@href",
    "//*[@id='single-column']//dt[contains(text(),'シリーズ')]/following-sibling::dd[1]//a/@href",
    "//td[contains(text(),'シリーズ')]/following-sibling::td//a/@href",
    "//th[contains(text(),'シリーズ')]/following-sibling::td//a/@href",
)
_SERIES_NAME_XPATHS = tuple(f"{xpath.removesuffix('/@href')}/text()" for xpath in _SERIES_LINK_XPATHS)


class MonoSeriesItem(BaseModel):
    """一览页上的一个商品; 同一部片的 DVD、蓝光、按需刻录各占一行."""

    content_id: str
    title: str | None = None
    cover_url: str | None = None
    actors: list[str] = Field(default_factory=list)

    @property
    def format_variant(self) -> bool:
        """商品编号在数字后还带字母 (``rbd934bod`` / ``hqis070dod``): 不是同号的标准 DVD 行."""
        return not self.content_id[-1:].isdigit()


class MonoSeriesPage(BaseModel):
    items: list[MonoSeriesItem]
    total: int | None = None
    """一览页声明的商品总数; 页面没写时为 ``None`` (调用方翻到空页为止)."""


def mono_series_url(series_id: str, page: int = 1) -> str:
    base = f"{MONO_BASE_URL}/list/=/article=series/id={series_id}/"
    return base if page <= 1 else f"{base}page={page}/"


def mono_detail_url(content_id: str) -> str:
    return f"{MONO_BASE_URL}/detail/=/cid={content_id}/"


def series_id_from_href(href: str) -> str | None:
    match = _SERIES_ID.search(href)
    return match.group(1) if match else None


def detail_series_id(html: Selector) -> str | None:
    """商品页「シリーズ」链接里的系列 ID; 通販、月額与レンタル的商品页同一套写法."""
    return series_id_from_href(extract_text(html, *_SERIES_LINK_XPATHS))


def detail_series(text: str) -> SeriesRef | None:
    """商品页的系列 (ID 与名称); 页面没有系列链接返回 ``None``."""
    html = Selector(text=text)
    series_id = detail_series_id(html)
    if series_id is None:
        return None
    return SeriesRef(id=series_id, name=extract_text(html, *_SERIES_NAME_XPATHS))


def parse_series_page(text: str) -> MonoSeriesPage:
    """解析一页系列商品一览. 标题去掉蓝光 / 按需刻录尾注, 演员名被截断 (以省略号结尾) 的不收."""
    html = Selector(text=text)
    items: list[MonoSeriesItem] = []
    for row in html.xpath("//ul[@id='list']/li"):
        match = _CONTENT_ID.search(row.xpath(".//p[@class='tmb']/a/@href").get(default=""))
        if match is None:
            continue
        title = _FORMAT_TAILS.sub("", row.xpath(".//span[@class='txt']/text()").get(default="").strip())
        cover = row.xpath(".//span[@class='img']/img/@src").get(default="").strip()
        actors = [
            name
            for raw in row.xpath(".//p[@class='sublink']//a/text()").getall()
            if (name := raw.strip()) and not name.endswith(_TRUNCATED)
        ]
        items.append(
            MonoSeriesItem(
                content_id=match.group(1),
                title=title or None,
                cover_url=f"https:{cover}" if cover.startswith("//") else (cover or None),
                actors=actors,
            )
        )
    total = _TOTAL.search(extract_text(html, "//div[contains(@class,'list-boxpagenation')]/p/text()"))
    return MonoSeriesPage(items=items, total=int(total.group(1)) if total else None)
