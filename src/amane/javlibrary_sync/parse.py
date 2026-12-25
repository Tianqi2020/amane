"""JavLibrary 页面解析 (纯函数, 不发请求).

- 列表页 ``mv_owned.php`` / ``mv_watched.php`` / ``mv_wanted.php`` (登录后才有): 每页 20 条, 行里有番号与站内编号.
- 详情页: 三个状态按钮 (我想要 / 看过了 / 已拥有) 与写接口用的影片 id (``$ajaxid``).
- 检索页: 唯一命中时站点直接跳到详情页, 否则是结果列表.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from parsel import Selector

from ..crawlers.parsing import is_same_number
from ..crawlers.sites.javlibrary import parse_ajax_id
from .codes import video_code_from_url

#: 列表页每页条数 (站点固定).
PAGE_SIZE = 20

_VIDEO_ID = re.compile(r'var\s+\$videoid\s*=\s*"([0-9A-Za-z]+)"')
_PAGE_PARAM = re.compile(r"[?&]page=(\d+)")
_TOTAL = re.compile(r"[:：]\s*(\d+)")


class ListKind(StrEnum):
    """账号上的三个影片清单; 取值同列表页文件名 ``mv_<值>.php``."""

    OWNED = "owned"
    WATCHED = "watched"
    WANTED = "wanted"


class NotAListPage(Exception):
    """页面不是登录后的列表页. ``logged_out`` 为真时是登录页 (登录失效), 否则是认不出的页面 (被拦截 / 改版)."""

    def __init__(self, *, logged_out: bool) -> None:
        self.logged_out = logged_out
        super().__init__("login page" if logged_out else "unrecognized list page")


class NotASearchPage(Exception):
    """检索返回的既不是详情页也不是结果页 (出错页、改版): 不能当成「站上没有」."""


@dataclass(frozen=True, slots=True)
class ListEntry:
    number: str
    """番号 (行标题的第一段)."""
    video_code: str
    """站内编号 (``javmeyiyzi``; 详情页地址 ``/cn/?v=<编号>``)."""


@dataclass(frozen=True, slots=True)
class ListPage:
    entries: tuple[ListEntry, ...]
    total: int | None
    """清单总数 (页首标题里的数字); 没解析出为 ``None``."""
    last_page: int
    """最后一页的页码 (没有分页器为 1)."""


@dataclass(frozen=True, slots=True)
class DetailState:
    video_code: str | None
    ajax_id: str | None
    """写接口用的影片 id; 页面没有 (被拦截页、改版) 为 ``None``."""
    number: str | None
    """页面上显示的番号 (``#video_id``); 写接口 id 只在番号与片库这部片对得上时才能用."""
    subscribed: bool
    watched: bool
    owned: bool


def number_from_title(title: str) -> str:
    """行标题 (``<番号> <片名>``) 的第一段."""
    parts = title.split(None, 1)
    return parts[0] if parts else ""


def parse_list_page(html: str) -> ListPage:
    """解析一页清单. 不是列表页 (登录页 / 认不出) 抛 ``NotAListPage``; 空清单是合法的 (有表格、没有行)."""
    sel = Selector(text=html)
    if not sel.xpath('//table[contains(@class, "videotextlist")]'):
        logged_out = bool(sel.xpath('//input[@type="password"]')) and bool(sel.xpath('//input[@id="userid"]'))
        raise NotAListPage(logged_out=logged_out)
    entries: list[ListEntry] = []
    for link in sel.xpath('//table[contains(@class, "videotextlist")]//td[@class="title"]/a'):
        title = (link.xpath("@title").get() or link.xpath("string(.)").get() or "").strip()
        code = video_code_from_url(link.xpath("@href").get() or "")
        number = number_from_title(title)
        if number and code:
            entries.append(ListEntry(number=number, video_code=code))
    total_text = sel.xpath('//div[@class="boxtitle"]/text()').get() or ""
    total_match = _TOTAL.search(total_text)
    pages = [
        int(m.group(1))
        for href in sel.xpath('//div[@class="page_selector"]//a/@href').getall()
        if (m := _PAGE_PARAM.search(href))
    ]
    return ListPage(
        entries=tuple(entries),
        total=int(total_match.group(1)) if total_match else None,
        last_page=max(pages, default=1),
    )


def _state_on(sel: Selector, span_id: str) -> bool:
    """状态按钮组的第一个按钮 (``smalldarkbutton``) 没有 ``hidden`` 表示该状态已设."""
    classes = sel.xpath(f'//div[@id="video_favorite_edit"]/span[@id="{span_id}"]/button[1]/@class').get() or ""
    names = classes.split()
    return "smalldarkbutton" in names and "hidden" not in names


def parse_detail_state(html: str) -> DetailState | None:
    """详情页的编号、写接口 id 与三个状态; 页面不是详情页 (没有状态区块) 返回 ``None``."""
    sel = Selector(text=html)
    if not sel.xpath('//div[@id="video_favorite_edit"]'):
        return None
    code = _VIDEO_ID.search(html)
    shown = (sel.xpath('//div[@id="video_id"]//td[@class="text"]/text()').get() or "").strip()
    return DetailState(
        video_code=code.group(1) if code else None,
        ajax_id=parse_ajax_id(html),
        number=shown or None,
        subscribed=_state_on(sel, "subscribed"),
        watched=_state_on(sel, "watched"),
        owned=_state_on(sel, "owned"),
    )


@dataclass(frozen=True, slots=True)
class SearchHit:
    """检索结果: 唯一命中时站点直接给详情页 (``detail``), 否则是结果列表里的编号 (``video_code``); 都没有 = 没找到."""

    detail: DetailState | None = None
    video_code: str | None = None


def parse_search_result(html: str, number: str) -> SearchHit:
    """``vl_searchbyid.php`` 的结果. 详情页要核对番号 (相近番号也会被重定向); 列表按标题里的番号精确匹配, 没有精确的不取.
    两种页面都不是时抛 ``NotASearchPage``; 没有结果的结果页 (有列表容器、没有条目) 是合法的「没找到」."""
    state = parse_detail_state(html)
    if state is not None:
        return SearchHit(detail=state) if state.number and is_same_number(state.number, number) else SearchHit()
    sel = Selector(text=html)
    if not sel.xpath(
        '//div[@class="videothumblist"] | //div[@class="video"] | //table[contains(@class, "videotextlist")]'
    ):
        raise NotASearchPage
    for item in sel.xpath('//div[@class="video"]'):
        link = item.xpath(".//a[@href]")
        if not link:
            continue
        title = (link[0].xpath("@title").get() or "").strip()
        code = video_code_from_url(link[0].xpath("@href").get() or "")
        if code and is_same_number(number_from_title(title), number):
            return SearchHit(video_code=code)
    return SearchHit()
