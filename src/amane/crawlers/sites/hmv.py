"""HMV&BOOKS online (hmv.co.jp): 影碟零售站, 有一批成人 DVD 的品番、标题、封面与简介. 最低优先级的兜底来源.

访问约束:

- **年龄确认**: 没有 ``CERTIFY`` cookie 时检索页与商品页都只回一张 20KB 左右的空壳 (``<title>`` 为空), 不报错也不跳转.
  ``GET /product/certifyset/age/18/`` 下发的就是 ``CERTIFY=CERTIFY=18&VISIT%5FDATE=`` (值里没有日期, 服务端不校验过期),
  因此直接写进 profile 的 cookie, 不必先请求一次. 空壳页按 ``AGE_VERIFICATION`` 失败抛出, 不当作「没找到」.
- **编码** Shift_JIS, 按 cp932 解码.
- **robots.txt**: ``/search/`` 与商品页没有禁止; ``/async/`` 禁止, 不请求.
- 服务端渲染, 无 Cloudflare.

检索 ``/search/keyword_<番号去掉短横线>/target_ALL/type_sr/``: 必须去掉短横线 (带横线搜不到), 无结果页含「は見つかりませんでした」.
检索是关键词模糊匹配, 结果里可能混入别的商品 (同片的蓝光版、同名周边), 因此逐个核对商品页的「カタログNo」
(``ld+json`` 的 ``productID``) 与番号去掉短横线后完全相同才采用, 最多核对 ``_MAX_CANDIDATES`` 个.

字段: 标题、カタログNo、发售日、封面 (竖版正面, 约 140x190)、简介; 时长只有部分商品写在简介里 (``収録時間: 110分``). 商品页没有系列、标签.
片商 / 发行商不取: ``ld+json`` 的 ``manufacturer`` 与「レーベル」都是 HMV 的发行商 (实测不同片商的片都写 ティーアイエス), 不是片商.
出演者: 多人作品读「キャスト」行, 单人作品 ``brand.name`` 即演员名 (商品要挂在同名艺人页下, 否则不取); 站内标题末尾会附上演员名, 已知演员名从标题末尾去掉.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote, unquote, urljoin

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, SourceError
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, fold_number

ENCODING = "cp932"
#: 年龄确认 cookie, 值与 ``/product/certifyset/age/18/`` 的 Set-Cookie 一致 (``VISIT_DATE`` 为空).
_AGE_COOKIE = {"CERTIFY": "CERTIFY=18&VISIT%5FDATE="}
_MAX_CANDIDATES = 3
_NOT_FOUND_TEXT = "は見つかりませんでした"
#: 简介结尾的出处标注, 不属于简介.
_PLOT_SOURCE = re.compile(r"\s*[（(]販売元資料より[）)]\s*$")
#: 站点把 ``<br>`` 双重转义后写成全角 ``＆lt;br＆gt;`` (不是 HTML 实体, 不会被解码), 按换行处理.
_PLOT_BREAK = re.compile(r"＆lt;br\s*/?＆gt;", re.IGNORECASE)
#: (fork) 「フォーマット」里算影碟的写法.
_VIDEO_FORMAT = re.compile(r"(DVD|Blu-?ray|BD|ブルーレイ|UHD|4K)", re.IGNORECASE)
#: (fork) 简介或「追加情報」行里写的片长.
_PLOT_RUNTIME = re.compile(r"収録時間\s*[:：]\s*(\d+)\s*分")
#: 标题末尾的版式注记.
_FORMAT_SUFFIX = re.compile(r"\s*[（(](?:ブルーレイディスク|Blu-ray Disc|DVD)[）)]\s*$")
#: 站内同名艺人的区分后缀 (``皆瀬あかり (Adult)``, 艺人页地址里写作 ``-Adult``), 不属于名字.
_ARTIST_DISAMBIGUATION = re.compile(r"\s*[（(]\s*Adult\s*[）)]\s*$", re.IGNORECASE)
#: 单人作品的 ``brand.name`` 不总是演员名.
_NOT_A_PERFORMER = frozenset({"adult", "アダルト", "v.a.", "various artists", "オムニバス"})


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
#: 商品下架后商品页 302 到 ``/product/soldout.asp``, 页面标题就是这句 (``品切れなどの理由により、販売されておりません``).
_SOLD_OUT_TEXT = "品切れなどの理由により、販売されておりません"


class _SoldOutError(Exception):
    """商品页已下架 (302 到下架页): 该站没有这部片, 不是故障."""


def _page_title(text: str) -> str:
    """页面 ``<title>`` 的文字. 不走 XPath: 下架页等带 ``<?xml ... ?>`` 声明与 ``xmlns`` 的页面会被 parsel 按 XML 解析, ``//title`` 取不到."""
    match = _TITLE.search(text)
    return _clean(match.group(1)) if match else ""


def _is_shell(text: str) -> bool:
    """未通过年龄确认的空壳页: 能正常打开的页面 ``<title>`` 都有内容."""
    return not _page_title(text)


def _product(html: Selector) -> dict[str, object] | None:
    """``ld+json`` 里的 Product 块; 没有或解析不出为 ``None``."""
    for raw in html.xpath('//script[@type="application/ld+json"]/text()').getall():
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product":
            return data
    return None


def _text(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    return _clean(value) if isinstance(value, str) else ""


def _info_rows(html: Selector) -> dict[str, list[str]]:
    """「基本情報」的行: 标签 → 值里的文字 (有链接按链接逐项, 否则整段文字)."""
    rows: dict[str, list[str]] = {}
    for row in html.xpath('//div[contains(@class,"singleBasicInfo")]//div[contains(@class,"listShort")]'):
        label = _clean("".join(row.xpath('./div[@class="left"]//text()').getall()))
        value = row.xpath('./div[@class="right"]')
        if not label or not value:
            continue
        links = extract_all_texts(value[0], ".//a/text()")
        rows.setdefault(label, links or [_clean("".join(value[0].xpath(".//text()").getall()))])
    return rows


def _non_video_formats(rows: dict[str, list[str]]) -> list[str]:
    """「フォーマット」写了、却没有一个是影碟时返回它们 (页面没写版式的照旧收)."""
    formats = rows.get("フォーマット") or []
    return [] if any(map(_VIDEO_FORMAT.match, formats)) else formats


def not_a_film(text: str) -> str | None:
    """商品页明确是别的东西 (CD / 唱片) 时返回理由; 重新解析据此撤掉以前收下的快照."""
    formats = _non_video_formats(_info_rows(Selector(text=text)))
    return f"不是影碟: {'、'.join(formats)}" if formats else None


def _plot(html: Selector) -> str | None:
    block = html.xpath(
        '//h2[contains(@class,"heading")][normalize-space()="内容詳細"]/parent::div/following-sibling::div[1]'
        '//p[contains(@class,"normalText")]'
    )
    if not block:
        return None
    text = _PLOT_BREAK.sub("\n", "".join(block[0].xpath(".//text()").getall()))
    text = _PLOT_SOURCE.sub("", "\n".join(line.strip() for line in text.replace("\xa0", " ").splitlines()).strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip() or None


_ARTIST_PAGE = re.compile(r"/artist_([^/]+?)_\d+/")


def _artist_page_name(product: dict[str, object]) -> str:
    """商品地址里的艺人页名字 (``/artist_<名字>_<数字 id>/``, 去掉同名艺人的 ``(Adult)`` 后缀); 没有艺人页返回空."""
    match = _ARTIST_PAGE.search(unquote(_text(product, "url")))
    return _performer(match.group(1)) if match else ""


def _performer(name: str) -> str:
    return _ARTIST_DISAMBIGUATION.sub("", _clean(name))


def _title(raw: str, performers: list[str]) -> str:
    """站内标题末尾附着演员名 (单人 ``<标题> <演员>``, 多人依次排开); 只去掉与已知演员名完全相同的尾段."""
    title = _FORMAT_SUFFIX.sub("", raw).strip()
    known = {name for name in performers if name}
    while True:
        head, _, tail = title.rpartition(" ")
        if head and tail in known:
            title = head.strip()
            continue
        return title


def _hmv_number(catalog: str) -> str:
    """カタログNo ``MXGS1151`` → ``MXGS-1151`` (字母前缀与数字之间补短横线); 形态不符原样返回."""
    match = re.fullmatch(r"([A-Za-z]+)(\d+)", catalog)
    return f"{match.group(1).upper()}-{match.group(2)}" if match else catalog


class HmvCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(name=SiteName.HMV, base_url="https://www.hmv.co.jp", cookies=dict(_AGE_COOKIE))

    async def _get(self, url: str) -> str:
        text = await self.client.get_html(url, cookies=self.cookies, encoding=ENCODING)
        if _SOLD_OUT_TEXT in _page_title(text):
            raise _SoldOutError(url)
        if _is_shell(text):
            raise SourceError(FailureReason.AGE_VERIFICATION, url=url, detail="age gate: empty shell page")
        return text

    async def _candidates(self, query: SearchQuery) -> list[str]:
        """检索结果里的商品链接 (去重, 保持站内顺序); 番号去掉短横线检索."""
        key = fold_number(query.number).upper().replace("_", "")
        if not key:
            return []
        try:
            text = await self._get(f"{self.base_url}/search/keyword_{quote(key)}/target_ALL/type_sr/")
        except _SoldOutError:
            return []
        if _NOT_FOUND_TEXT in text:
            return []
        html = Selector(text=text)
        hrefs = html.xpath('//ul[contains(@class,"resultList")]/li//h3[contains(@class,"title")]/a/@href').getall()
        return list(dict.fromkeys(urljoin(self.base_url + "/", href) for href in hrefs))

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        found = await self._candidates(query)
        return found[0] if found else None

    async def _fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        """检索 → 逐个核对商品页的カタログNo, 第一个相同的采用 (所以不走基类的单地址 ``_search`` → ``_scrape``)."""
        candidates = (await self._candidates(query))[:_MAX_CANDIDATES]
        if not candidates:
            self.logger.info("search miss", number=query.number)
            return None
        for url in candidates:
            with capture_detail():
                result = await self._scrape(url, options)
            if result is not None and fold_number(result.number) == fold_number(query.number):
                result.number = query.number
                self.logger.info("scrape ok", number=query.number, url=url)
                return result
            self.logger.info("catalog number mismatch, next candidate", number=query.number, url=url)
        self.logger.info("search miss: no candidate has the catalog number", number=query.number)
        return None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        """解析商品页; 番号取自カタログNo (补短横线), 是否就是要找的那部由调用方核对."""
        try:
            html = Selector(text=await self._get(url))
        except _SoldOutError:
            self.logger.info("product sold out", url=url)
            return None
        product = _product(html)
        if product is None:
            return None
        catalog = _text(product, "productID")
        raw_title = _text(product, "name")
        if not catalog or not raw_title:
            return None

        rows = _info_rows(html)
        if formats := _non_video_formats(rows):  # (fork) 同样的カタログNo 也有 CD / 唱片
            self.logger.info("product is not a video disc", url=url, format=formats)
            return None
        performers = [name for name in map(_performer, rows.get("キャスト", [])) if name]
        if not performers:
            brand = product.get("brand")
            name = _performer(_text(brand, "name")) if isinstance(brand, dict) else ""
            # 没有「キャスト」行时, brand.name 只有在商品挂在同名艺人页下 (商品地址 ``/artist_<名字>_<id>/item_...``) 才当演员:
            # 挂在通用的 ``Adult`` 艺人页下、或艺人页名字对不上时, brand.name 不一定是演员 (可能是厂牌等), 宁可不取.
            if name and name.casefold() not in _NOT_A_PERFORMER and _artist_page_name(product) == name:
                performers = [name]
        title = _title(raw_title, performers)
        if not title:
            return None

        release = _text(product, "releaseDate") or None
        cover = _text(product, "image")
        plot = _plot(html)
        # (fork) 片长写在简介里, 或只写在「追加情報」行
        runtime = _PLOT_RUNTIME.search(plot or "") or _PLOT_RUNTIME.search(" ".join(rows.get("追加情報", [])))
        return MediaMetadata(
            number=_hmv_number(catalog),
            title=title,
            actors=film_actors(performers),
            plot=plot,
            runtime=int(runtime.group(1)) if runtime else None,
            release=release,
            release_physical=release,
            poster_urls=[cover] if cover else [],
            source_url=_text(product, "url") or url,
        )
