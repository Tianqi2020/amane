"""(fork) JAVten (javten.com) 日文 JAV 分区: 兜底来源 (第三段), 只补出演者.

整站在 Cloudflare 后面, 连接方式同 javlibrary (``needs_browser``, 走默认浏览器后端链); 不进角落小窗.

**页面结构没有对着真实页面核对** (编写时取不到页面). 依据:

- 详情页网址 ``/ja/jav/video/<站内号>/<番号>``: 用户给出的实际网址. 站内号拼不出来, 要先搜.
- 搜索 ``/search?kw=<关键字>``, 只有一条命中时直接落到详情页 (``og:url`` / canonical): 公开爬虫 (peach ``sources/javten.py``,
  mdcz ``crawler/sites/fc2hub.ts``, OpenAver ``fc2_javten.py``) 在本站 FC2 分区的做法; JAV 分区是否用同一地址未核实.
- 详情页字段: FC2 页有 JSON-LD ``Movie`` (mdcz); JAV 页未知, 所以按 JSON-LD 与「标签: 值」两种写法宽松解析.

认不出的页面一律按暂时失败抛出并记日志, 原页随快照存进第一层, 以后按它校正解析. 身份核对 (番号 / 标题 / 发售日 / 片长) 走第三段现有规则.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any, override
from urllib.parse import quote, unquote, urljoin, urlsplit

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError, classify_block
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import BrokenDetailError, Crawler, CrawlerProfile
from ..http import capture_detail, capture_response
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import is_same_number

SEARCH_PATH = "/search?kw="

_DETAIL_PATH = re.compile(r"^/(?:(?P<lang>[a-z]{2})/)?jav/video/(?P<inner>\d+)/(?P<slug>[^/]+)/?$", re.IGNORECASE)
_DETAIL_PAGE_KEEP = 8

_TITLE_LABELS = ("品番", "番号", "商品番号")
_DATE_LABELS = ("発売日", "配信開始日", "配信日", "販売日", "リリース日")
_RUNTIME_LABELS = ("収録時間", "再生時間", "収録分数")
_ACTOR_LABELS = ("出演者", "出演女優", "出演", "女優", "女優名")
_STUDIO_LABELS = ("メーカー", "制作会社", "スタジオ")
_PUBLISHER_LABELS = ("レーベル",)
_LABEL_TEXT = re.compile(
    r"^[\s■【]*(?P<label>"
    + "|".join(
        sorted(
            (
                *_TITLE_LABELS,
                *_DATE_LABELS,
                *_RUNTIME_LABELS,
                *_ACTOR_LABELS,
                *_STUDIO_LABELS,
                *_PUBLISHER_LABELS,
                "監督",
                "シリーズ",
                "ジャンル",
                "タグ",
            ),
            key=len,
            reverse=True,
        )
    )
    + r")[\s】]*(?:[:：]\s*(?P<rest>.*?))?\s*$",
    re.DOTALL,
)
_LABEL_ELEMENTS = "|".join(
    f"//{tag}[not(ancestor::nav or ancestor::header or ancestor::footer)]"
    for tag in ("th", "td", "dt", "span", "strong", "b", "div", "p", "li", "h4", "h5", "h6", "label")
)
_VALUE_TRIM = " \t\r\n:：/／、,，|・"
_NAME_SEPARATOR = re.compile(r"[、,，/／|\n]")
_NO_NAME = re.compile(r"^(?:[-‐―ー—－?？*＊.…]+|不明|なし|未定|素人|N/?A)$", re.IGNORECASE)
_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_ISO_DURATION = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?$", re.IGNORECASE)
_CLOCK = re.compile(r"(?<!\d)(\d{1,2}):(\d{2}):\d{2}(?!\d)")
_MINUTES = re.compile(r"(\d+)\s*(?:分|min)", re.IGNORECASE)
_SITE_SUFFIX = re.compile(r"\s*[|｜\-–—]\s*(?:JAV\s*ten|javten\.com).*$", re.IGNORECASE)


def _element_text(node: Any) -> str:
    return " ".join("".join(node.itertext()).split())


def _is_label(node: Any) -> bool:
    return _LABEL_TEXT.match((node.text or "").strip()) is not None


def _values_after(node: Any) -> list[str]:
    """标签元素之后的值: 优先取链接文字, 没有链接取第一段文字; 遇到下一个标签为止."""
    links: list[str] = []
    texts: list[str] = []

    def take(text: str | None) -> None:
        if text and (cleaned := " ".join(text.split()).strip(_VALUE_TRIM)):
            texts.append(cleaned)

    take(node.tail)
    for sibling in node.itersiblings():
        if not isinstance(sibling.tag, str):  # 注释
            take(sibling.tail)
            continue
        if _is_label(sibling):
            break
        anchors = [sibling] if sibling.tag == "a" else list(sibling.iter("a"))
        links.extend(text for a in anchors if (text := _element_text(a)))
        if not anchors and sibling.tag not in ("br", "script", "style"):
            take(_element_text(sibling))
        take(sibling.tail)
        if sibling.tag in ("td", "dd"):
            break
    return links or texts[:1]


def labeled_values(html: Selector, labels: tuple[str, ...]) -> list[str]:
    """页面里「<标签>: 值」的值: 表格 / 定义列表 / 行内标签几种写法都认; 按 ``labels`` 的顺序取第一个有值的标签."""
    found: dict[str, list[str]] = {}
    for element in html.xpath(_LABEL_ELEMENTS):
        node = element.root
        match = _LABEL_TEXT.match((node.text or "").strip())
        if match is None or match["label"] not in labels or match["label"] in found:
            continue
        rest = (match["rest"] or "").strip(_VALUE_TRIM)
        children = [text for a in node.iter("a") if (text := _element_text(a))]
        values = children or ([rest] if rest else _values_after(node))
        if values:
            found[match["label"]] = values
    return next((found[label] for label in labels if label in found), [])


def _json_ld_records(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _json_ld_records(item)
    elif isinstance(value, dict):
        yield value
        yield from _json_ld_records(value.get("@graph"))


def movie_json_ld(html: Selector) -> dict[str, Any]:
    for script in html.xpath('//script[@type="application/ld+json"]/text()').getall():
        try:
            data = json.loads(script, strict=False)
        except ValueError:
            continue
        for record in _json_ld_records(data):
            kind = record.get("@type")
            if {"Movie", "VideoObject"} & set(kind if isinstance(kind, list) else [str(kind)]):
                return record
    return {}


def _json_names(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    names = [item.get("name") if isinstance(item, dict) else item for item in items]
    return [name.strip() for name in names if isinstance(name, str) and name.strip()]


def clean_actor_names(values: list[str]) -> list[str]:
    names = (part.strip() for value in values for part in _NAME_SEPARATOR.split(value))
    return list(dict.fromkeys(name for name in names if name and len(name) <= 40 and not _NO_NAME.match(name)))


def parse_date(text: str) -> str | None:
    match = _DATE.search(text)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}" if 1 <= month <= 12 and 1 <= day <= 31 else None


def parse_runtime(text: str) -> int | None:
    text = text.strip()
    if match := _ISO_DURATION.match(text):
        return int(match[1] or 0) * 60 + int(match[2] or 0) or None
    if match := _CLOCK.search(text):
        return int(match[1]) * 60 + int(match[2]) or None
    if match := _MINUTES.search(text):
        return int(match[1]) or None
    return int(text) or None if text.isdigit() else None


def _number_pattern(number: str) -> re.Pattern[str]:
    body = r"[-_ ]?".join(re.escape(part) for part in re.split(r"[-_ ]", number) if part)
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![0-9])", re.IGNORECASE)


def _clean_title(text: str, number: str) -> str:
    text = _SITE_SUFFIX.sub("", " ".join(text.split()))
    pattern = _number_pattern(number).pattern
    return re.sub(rf"^[\[【(]?\s*{pattern}\s*[\]】)]?\s*", "", text, flags=re.IGNORECASE).strip(" -|｜:：")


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
        text = await self.client.get_html(url)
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
        if links:  # 结果列表里都是别的番号
            return None
        # 「没有结果」的页面长什么样还不知道: 不当「站内没有」记, 原页留下来供校正.
        self.logger.warning("javten search page not recognized", number=number, url=url, length=len(text))
        with capture_detail():
            capture_response(
                method="GET", url=url, http_status=None, content_type="text/html", body=text.encode("utf-8")
            )
        raise SourceError(classify_block(text) or FailureReason.PARSE_ERROR, detail="检索页认不出", url=url)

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
        data = movie_json_ld(html)
        og_title = html.xpath('//meta[@property="og:title"]/@content').get() or ""
        headings = [_element_text(node.root) for node in html.xpath("//h1")]

        # 番号确认: 页面自己标的品番优先, 对不上就不认; 没有这一栏时要求页面标题里带这个番号.
        stated = labeled_values(html, _TITLE_LABELS)
        if stated:
            if not is_same_number(stated[0], number):
                return None
        else:
            pattern = _number_pattern(number)
            seen = [*headings, og_title, html.xpath("//title/text()").get() or ""]
            seen += _json_names(data.get("name")) + _json_names(data.get("identifier"))
            if not any(pattern.search(value) for value in seen):
                return None

        candidates = [*_json_names(data.get("name")), og_title, *headings]
        title = next((cleaned for value in candidates if (cleaned := _clean_title(value, number))), None)

        def first(labels: tuple[str, ...]) -> str:
            values = labeled_values(html, labels)
            return values[0] if values else ""

        release = parse_date(first(_DATE_LABELS)) or parse_date(str(data.get("datePublished") or ""))
        runtime = parse_runtime(first(_RUNTIME_LABELS)) or parse_runtime(str(data.get("duration") or ""))
        actors = clean_actor_names(_json_names(data.get("actor"))) or clean_actor_names(
            labeled_values(html, _ACTOR_LABELS)
        )
        return MediaMetadata(
            number=number,
            title=title,
            actors=film_actors(actors),
            studio=first(_STUDIO_LABELS) or None,
            publisher=first(_PUBLISHER_LABELS) or None,
            release=release,
            runtime=runtime,
            source_url=url,
        )
