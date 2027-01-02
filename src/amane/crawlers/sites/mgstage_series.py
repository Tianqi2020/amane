"""MGStage 的系列作品一览 (fork): 站内检索按系列筛 (``cSearch.php?series[]=<检索键>``), 每页最多 120 部.

检索键是详情页「シリーズ」链接里的 ``series[]`` 参数值 (系列名加 ``_0`` 后缀). 一览每项只有番号、标题、出演、
封面 (``pb_e``) 与剧照 (``cap_e``), 没有发售日与片长: 需要时另取详情页 (``parse_detail_page``).
番号保留站点写法 (``224DTSL-025``), 规范化由清单入库时统一做.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote

import structlog
from parsel import Selector

from ... import task_issues
from ..models import SeriesWork
from ..parsing import extract_all_texts, extract_text
from .mgstage import parse_detail_page

if TYPE_CHECKING:
    from ..models import MediaMetadata
    from .mgstage import MGStageCrawler

logger = structlog.get_logger(__name__)

PAGE_SIZE = 120
MAX_PAGES = 30
"""一个系列最多翻这么多页 (3600 部); 站点给的总数更多时只取前面这些, 免得解析错的总数让任务翻个没完."""

_DETAIL_PATH = re.compile(r"/product/product_detail/([^/]+)/")
_TOTAL = re.compile(r"([\d,]+)\s*タイトル中")


@dataclass(frozen=True)
class SeriesPage:
    """一页检索结果; ``total`` 是站点写的总部数, 页面上找不到时为 None (空结果页没有这一行)."""

    total: int | None
    works: list[SeriesWork]


def series_url(base_url: str, key: str, page: int) -> str:
    """按系列检索的第 ``page`` 页 (从 1 起), 新着顺."""
    return f"{base_url}/search/cSearch.php?series[]={quote(key, safe='')}&type=top&sort=new&list_cnt={PAGE_SIZE}&page={page}"


def parse_series_page(text: str) -> SeriesPage:
    """检索结果页 -> 本页作品 (按页面顺序, 同番号只留第一条)."""
    html = Selector(text=text)
    total_text = extract_text(html, 'normalize-space(//p[@class="search_text"])')
    total_match = _TOTAL.search(total_text)
    works: list[SeriesWork] = []
    seen: set[str] = set()
    for item in html.xpath('//ul[contains(@class, "product_list")]/li'):
        href = extract_text(item, './/a[contains(@href, "/product/product_detail/")]/@href')
        match = _DETAIL_PATH.search(href)
        if match is None or match[1].upper() in seen:
            continue
        number = match[1].upper()
        seen.add(number)
        title = extract_text(item, 'normalize-space(.//a[contains(@class, "title")])')
        actors = [name.strip() for name in extract_all_texts(item, './/p[@class="actor"]/a/text()') if name.strip()]
        images = extract_all_texts(item, './/div[contains(@class, "sample_image_btn")]/a/@href')
        cover = next((url for url in images if "/pb_e_" in url), None)
        stills = [url for url in images if "/cap_e_" in url]
        works.append(
            SeriesWork(
                number=number,
                title=title or None,
                cover_url=cover,
                actors=actors,
                still_sets=[stills] if stills else [],
            )
        )
    return SeriesPage(total=int(total_match[1].replace(",", "")) if total_match else None, works=works)


async def fetch_series_works(crawler: MGStageCrawler, key: str, *, max_pages: int = MAX_PAGES) -> list[SeriesWork]:
    """系列全部作品 (站点番号写法). 请求失败抛 ``RequestError``; 系列不存在时返回空列表.

    按第一页写的总数翻页; 某页一部都没有就停 (总数比实际多或站点改了版式).
    """
    works: list[SeriesWork] = []
    seen: set[str] = set()
    pages = 1
    page = 1
    while page <= min(pages, max_pages):
        text = await crawler.client.get_html(series_url(crawler.base_url, key, page), cookies=crawler.cookies)
        parsed = parse_series_page(text)
        if page == 1 and parsed.total is not None:
            pages = max(1, math.ceil(parsed.total / PAGE_SIZE))
        fresh = [work for work in parsed.works if work.number not in seen]
        if not fresh:
            break
        seen.update(work.number for work in fresh)
        works.extend(fresh)
        page += 1
    else:
        if pages > max_pages:  # 到了翻页上限, 记下来没取全
            logger.warning("mgstage series truncated", series=key, pages=pages, max_pages=max_pages, works=len(works))
            task_issues.warn("取 MGStage 系列一览", key, f"超过翻页上限 {max_pages} 页, 只取了前 {len(works)} 部")
    return works


async def fetch_work_detail(crawler: MGStageCrawler, site_number: str) -> MediaMetadata | None:
    """一部作品的详情页 (取发售日与片长用); 页面没有标题 (下架 / 年龄确认) 返回 None, 请求失败抛 ``RequestError``."""
    url = f"{crawler.base_url}/product/product_detail/{quote(site_number, safe='')}/"
    text = await crawler.client.get_html(url, cookies=crawler.cookies)
    return parse_detail_page(text, url) if text else None
