"""(fork) JAVten (javten.com) 日文 JAV 分区: 兜底来源 (第三段), 只补出演者.

整站在 Cloudflare 后面, 连接方式同 javlibrary (用户 12-27): ``needs_browser``, 走默认浏览器后端链, 并和它一样归角落小窗管
(``network.browser.corner_window.sites``). 先走远端过盾服务; 远端没过或连不上, 在告警栏问要不要开本机小窗 (``corner_window.confirm``);
没人点时这次按推迟返回, 影片记进兜底站失败表稍后补抓, 任务照常往下走.

页面结构的依据 (网页存档 2026 年的快照, 没有对着实时页面核对):

- 详情页 ``/ja/jav/video/<站内号>/<番号>``: 番号在 ``h1.fc2-id``, 片名在 ``h1.fc2-title``, 其余是 ``div.detail-item`` 里的
  「``detail-label`` / ``detail-value``」成对字段 (手机与桌面版各一份), 没填的值写 ``-----``. 看过的几页「出演者」都没填,
  有值时按链接文字取 (未核对).
- 列表页的条目是卡片, 详情页链接指向同样的地址.
- 搜索: 页面表单 ``POST /ja/jav/search/post`` (带 CSRF 令牌, 过盾通道发不了); 这里直接 ``GET /ja/jav/search?kw=``,
  是按本站另一分区存档里的 ``/en/search?kw=`` 推出来的, **有码区的搜索页没有存档, 没核实**. 上线后用 amane 随快照存下的页面
  校正. 「没有结果」页同样没有存档.
  只有一条命中时直接落到详情页 (公开爬虫在 FC2 分区的观察) 也按 canonical 处理.
- 列表里都是别的番号时, 只有页面回显了检索词 (标题、大标题或搜索框) 才算搜索结果页、记「站内没有」; 检索页 404、落到首页
  带推荐卡片之类都按认不出处理.

限速 (默认值见 ``config/manager.py`` 的 ``_SITE_CONFIG_DEFAULTS``) 各层的依据:

- 站点层: 本站自己的访问限制**没核实**; 现用节奏 (每次 5 到 7 秒、同时 1 个) 是照 javlibrary 定的 (用户 12-27、12-30), 不是实测.
  本站要过盾, 全部请求整站一份 (用户 12-30; ``enums.CLEARANCE_SITES``), 不按出口分、不走默认出口.
- 账号层: 不适用, 本爬虫不登录、不带账号 (本模块没有声明登录表单).
- IP 层: Cloudflare 按出口 IP 的门槛**没核实**; 请求从过盾服务 (或角落小窗所在本机) 的出口发出, 与经同一出口访问的其他站分开计数
  (限速按来源算), 是否在 Cloudflare 那边叠加**没核实**.

认不出的页面一律按暂时失败抛出并记日志, 原页随快照存进第一层, 以后按它校正解析. 身份核对 (番号 / 标题 / 发售日 / 片长) 走第三段现有规则.
"""

from __future__ import annotations

import re
from typing import override
from urllib.parse import quote, unquote, urljoin, urlsplit

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError, classify_block
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import BrokenDetailError, Crawler, CrawlerProfile
from ..http import capture_detail, capture_response
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import is_same_number

SEARCH_PATH = "/ja/jav/search?kw="
"""检索地址是推出来的, **没核实** (见模块说明); 上线后用 amane 存下的页面校正."""

_DETAIL_PATH = re.compile(r"^/(?:(?P<lang>[a-z]{2})/)?jav/video/(?P<inner>\d+)/(?P<slug>[^/]+)/?$", re.IGNORECASE)
_DETAIL_PAGE_KEEP = 8

_NUMBER_LABELS = ("DVD ID", "配信ID", "商品ID")
_DATE_LABEL = "発売日"
_RUNTIME_LABEL = "収録時間"
_ACTOR_LABEL = "出演者"
_STUDIO_LABEL = "メーカー"
_PUBLISHER_LABEL = "レーベル"
_NAME_SEPARATOR = re.compile(r"[、,，/／|\n]")
_NO_NAME = re.compile(r"^(?:[-‐―ー—－?？*＊.…]+|不明|なし|未定|素人|N/?A)$", re.IGNORECASE)
_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
#: 本站给类别 / 片商等附的英文名 (「巨乳(Big Tits)」「ROCKET(ROCKET)」).
_LATIN_SUFFIX = re.compile(r"(?<=.)\s*\([A-Za-z0-9 .,'&!\-]+\)$")
_MINUTES = re.compile(r"(\d+)\s*(?:分|min)", re.IGNORECASE)


def _text(node: Selector) -> str:
    return " ".join("".join(node.xpath(".//text()").getall()).split())


def detail_values(html: Selector, label: str) -> list[str]:
    """信息栏里 ``label`` 的值: 有链接取链接文字, 否则整格文字; 占位 (``-----``) 当没有. 手机 / 桌面两份取第一份有值的."""
    for item in html.css("div.detail-item"):
        if _text_of(item, "div.detail-label") != label:
            continue
        cell = item.css("div.detail-value")
        values = [_text(a) for a in cell.css("a")] or [_text(c) for c in cell]
        values = [_LATIN_SUFFIX.sub("", value) for value in values]
        if kept := [value for value in values if value and not _NO_NAME.match(value)]:
            return kept
    return []


def _text_of(node: Selector, css: str) -> str:
    found = node.css(css)
    return _text(found[0]) if found else ""


def clean_actor_names(values: list[str]) -> list[str]:
    names = (part.strip() for value in values for part in _NAME_SEPARATOR.split(value))
    return list(dict.fromkeys(name for name in names if name and len(name) <= 40 and not _NO_NAME.match(name)))


def parse_date(text: str) -> str | None:
    match = _DATE.search(text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}" if 1 <= month <= 12 and 1 <= day <= 31 else None


_ECHO_PLACES = '//title/text() | //h1//text() | //h2//text() | //input[@name="kw" or @type="search"]/@value'


def echoes_keyword(html: Selector, keyword: str) -> bool:
    """页面的标题、大标题或搜索框回显了检索词: 这是这次检索的结果页 (结果卡片里的番号不算)."""
    wanted = re.compile(rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])", re.IGNORECASE)
    return any(wanted.search(text) for text in html.xpath(_ECHO_PLACES).getall())


def parse_runtime(text: str) -> int | None:
    match = _MINUTES.search(text)
    return int(match[1]) or None if match else None


class JavtenCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @property
    def _detail_pages(self) -> dict[str, str]:
        pages: dict[str, str] | None = vars(self).get("_detail_pages_store")
        if pages is None:
            pages = {}
            setattr(self, "_detail_pages_store", pages)  # noqa: B010
        return pages

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVTEN,
            base_url="https://javten.com",
            needs_browser=True,
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.ACTORS}),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        return query.content_type in (None, ContentType.CENSORED)

    def _detail_link(self, href: str, page_url: str) -> tuple[str | None, str, str] | None:
        """本站 JAV 详情页链接 → (语言段, 日文详情页地址, 番号); 别的链接返回 ``None``."""
        parts = urlsplit(urljoin(page_url, href.strip()))
        host = (parts.hostname or "").removeprefix("www.")
        match = _DETAIL_PATH.match(parts.path)
        if match is None or host != (urlsplit(self.base_url).hostname or "").removeprefix("www."):
            return None
        lang = match["lang"].lower() if match["lang"] else None
        number = unquote(match["slug"])
        return lang, f"{self.base_url}/ja/jav/video/{match['inner']}/{quote(number)}", number

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = query.number
        url = f"{self.base_url}{SEARCH_PATH}{quote(number)}"
        try:
            text = await self.client.get_html(url)
        except SourceError as exc:
            if exc.reason is not FailureReason.NOT_FOUND:
                raise
            # 检索地址是推出来的, 它 404 不说明站内没有这部片
            failure = exc.failure if isinstance(exc, RequestError) else None
            body = failure.body if failure is not None and failure.body else b""
            raise self._unrecognized(number, url, body.decode("utf-8", errors="replace"), http_status=404) from exc
        html = Selector(text=text)

        # 只有一条命中时检索直接落到详情页: 按它自报的地址确认番号, 页面留给 ``_scrape`` 用, 不再请求一次.
        for href in html.xpath('//link[@rel="canonical"]/@href | //meta[@property="og:url"]/@content').getall():
            link = self._detail_link(href, url)
            if link is None:
                continue
            lang, detail_url, found = link
            if not is_same_number(found, number):
                return None
            if lang in (None, "ja"):
                self._detail_pages[detail_url] = text
                while len(self._detail_pages) > _DETAIL_PAGE_KEEP:
                    self._detail_pages.pop(next(iter(self._detail_pages)))
            return detail_url

        links = [
            link for href in html.xpath("//a/@href").getall() if (link := self._detail_link(href, url)) is not None
        ]
        matched = [detail_url for _, detail_url, found in links if is_same_number(found, number)]
        if matched:
            return matched[0]
        if links and echoes_keyword(html, number):  # 结果列表里都是别的番号
            return None
        # 「没有结果」的页面长什么样还不知道: 不当「站内没有」记, 原页留下来供校正.
        raise self._unrecognized(number, url, text)

    def _unrecognized(self, number: str, url: str, text: str, *, http_status: int | None = None) -> SourceError:
        """认不出的检索页: 记日志、留存原页, 返回要抛的暂时失败."""
        self.logger.warning("javten search page not recognized", number=number, url=url, length=len(text))
        with capture_detail():
            capture_response(
                method="GET", url=url, http_status=http_status, content_type="text/html", body=text.encode("utf-8")
            )
        reason = classify_block(text) or FailureReason.PARSE_ERROR
        return SourceError(reason, http_status=http_status, detail="检索页认不出", url=url)

    @override
    async def _scrape_hit(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        result = await self._scrape(url, options)
        if result is None:  # 认不出 / 番号对不上: 按暂时失败抛出, 详情阶段截到的原页随这次尝试留存
            raise BrokenDetailError(FailureReason.PARSE_ERROR, detail="详情页认不出", url=url)
        return result

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        link = self._detail_link(url, url)
        if link is None:
            return None
        _, _, number = link
        text = self._detail_pages.pop(url, None)
        if text is None:
            text = await self.client.get_html(url)
        else:  # 检索已经取到的详情页: 照样交给详情阶段的页面截取
            capture_response(
                method="GET", url=url, http_status=None, content_type="text/html", body=text.encode("utf-8")
            )
        result = self.parse_detail(text, url, number)
        if result is None:
            self.logger.warning("javten detail page not recognized", number=number, url=url, length=len(text))
        elif not result.actors:
            self.logger.warning("javten detail page without actors", number=number, url=url)
        return result

    def parse_detail(self, text: str, url: str, number: str) -> MediaMetadata | None:
        """详情页 → 结果; 页面认不出、或写的是别的番号时返回 ``None``."""
        html = Selector(text=text)
        stated = [_text_of(html, "h1.fc2-id"), *(v for label in _NUMBER_LABELS for v in detail_values(html, label))]
        if not any(value and is_same_number(value, number) for value in stated):
            return None

        def first(label: str) -> str:
            values = detail_values(html, label)
            return values[0] if values else ""

        return MediaMetadata(
            number=number,
            title=_text_of(html, "h1.fc2-title") or None,
            actors=film_actors(clean_actor_names(detail_values(html, _ACTOR_LABEL))),
            studio=first(_STUDIO_LABEL) or None,
            publisher=first(_PUBLISHER_LABEL) or None,
            release=parse_date(first(_DATE_LABEL)),
            runtime=parse_runtime(first(_RUNTIME_LABEL)),
            source_url=url,
        )
