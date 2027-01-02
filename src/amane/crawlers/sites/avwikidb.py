"""(fork) avwikidb.com 作品页: 兜底来源 (第三段), 只在一部片一个演员都没有时补演员 (``rescue.EMPTY_CAST_ONLY_SITES``).

**解析尚未用真实页面样本核对过**: 标签文字 (品番 / 出演 / 配信開始日 / 収録時間 / レーベル / シリーズ / 監督)、网址与页面结构都来自旁人的描述,
「找不到」页的文字 (``_NOT_FOUND_MARKS``) 是推测值. 合入前要拿真实页面核对.

站点直连是 Cloudflare 质询, 只经过盾服务 (solver) 取页, clearance 跨重启复用, 走直连 (不设代理), 过盾写法与 xslist 相同.
限速: 3 秒一次、同时 1 个, 是用户定的取值; 站点层的限速 **没核实** (没看过 robots.txt / 使用条款, 站点没有公开说明).

除演员外的字段 (标题 / 配信日 / 片长 / 厂牌 / 系列 / 导演) 只解析进快照供身份核对, 不往影片里填 (``rescue_fields`` 只有演员).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, override
from urllib.parse import quote

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError, classify_block
from ...parsing.actor_name import split_outside_brackets
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from .avbase import work_key

if TYPE_CHECKING:
    from collections.abc import Sequence

_ACTOR_SEP = re.compile(r"[/、／,，]")
_NUMBER = re.compile(r"^\d*[A-Z]+[-_ ]?\d+$")
_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_MINUTES = re.compile(r"(\d{1,4})")
_EMPTY_VALUE = re.compile(r"^[-－—‐ー]*$")
_TITLE_PREFIX = re.compile(r"^\s*[【\[]\s*[^】\]]+\s*[】\]]\s*")
_NOT_FOUND_MARKS = ("404", "Not Found", "ページが見つかりません", "お探しのページ")
"""推测值 (没核实): 只在页面没有作品信息块时, 在 ``<title>`` / ``<h1>`` 里找; 都不中按取页失败算, 不当「站内没有」."""

_NUMBER_LABELS = ("品番",)
_ACTOR_LABELS = ("出演", "出演者")
_RELEASE_LABELS = ("配信開始日",)
_RUNTIME_LABELS = ("収録時間",)
_LABEL_LABELS = ("レーベル",)
_SERIES_LABELS = ("シリーズ",)
_DIRECTOR_LABELS = ("監督",)
_BLOCK_LABELS = (*_ACTOR_LABELS, *_RELEASE_LABELS)
"""作品信息块的认定: 除「品番」外还要含这些标签之一 (排除导航栏与相关作品卡片)."""


def page_url(base_url: str, number: str) -> str | None:
    """番号 → 作品页网址 (``/work/NSFS-002/``); 不像番号返回 ``None``. 本期不做站内检索."""
    code = number.strip().upper()
    if not _NUMBER.match(code):
        return None
    return f"{base_url}/work/{quote(code, safe='-_')}/"


def _text(node: Selector) -> str:
    return " ".join("".join(node.xpath(".//text()").getall()).split())


def _label_of(node: Selector) -> str:
    return _text(node).rstrip(" :：")


def _value(block: Selector, labels: Sequence[str]) -> Selector | None:
    """标签文字 → 值节点 (同行下一格 / 下一个兄弟节点). 标签外面还包着只含它自己的元素时逐层上移再找兄弟."""
    for label in labels:
        for node in block.xpath(f'.//*[contains(., "{label}")]'):
            if _label_of(node) != label:
                continue
            current: Selector | None = node
            while current is not None and _label_of(current) == label:
                sibling = current.xpath("./following-sibling::*[1]")
                if sibling:
                    return sibling[0]
                parent = current.xpath("./parent::*")
                current = parent[0] if parent else None
    return None


def _value_text(block: Selector, labels: Sequence[str]) -> str:
    node = _value(block, labels)
    text = _text(node) if node is not None else ""
    return "" if _EMPTY_VALUE.match(text) else text


def _info_block(html: Selector, number: str) -> tuple[Selector | None, bool]:
    """(品番与查询番号相符的作品信息块, 页面上有没有任何作品信息块).

    信息块 = 「品番」标签往上、第一个同时含出演 / 配信開始日 标签的祖先."""
    found_any = False
    for label in html.xpath('//*[contains(., "品番")]'):
        if _label_of(label) not in _NUMBER_LABELS:
            continue
        for block in reversed(label.xpath("./ancestor::*")):
            if not any(_value(block, (name,)) is not None for name in _BLOCK_LABELS):
                continue
            found_any = True
            if work_key(_value_text(block, _NUMBER_LABELS)) == work_key(number):
                return block, True
            break
    return None, found_any


def _actor_names(block: Selector) -> list[str]:
    node = _value(block, _ACTOR_LABELS)
    if node is None:
        return []
    names = [_text(a) for a in node.xpath("./descendant-or-self::a")]
    if not any(names):
        names = [n.strip() for n in split_outside_brackets(_text(node), _ACTOR_SEP)]
    return list(dict.fromkeys(n for n in names if n and not _EMPTY_VALUE.match(n)))


def _iso_date(text: str) -> str | None:
    match = _DATE.search(text)
    return f"{match[1]}-{int(match[2]):02d}-{int(match[3]):02d}" if match else None


def parse_work_page(text: str, url: str, number: str) -> MediaMetadata | None:
    """作品页 → 元数据; 没有「品番与 ``number`` 相符的作品信息块」返回 ``None``."""
    html = Selector(text=text)
    block, _ = _info_block(html, number)
    if block is None:
        return None
    heading = " ".join(" ".join(html.xpath("//h1//text()").getall()).split())
    title = _TITLE_PREFIX.sub("", heading)
    if title.upper().startswith(number.strip().upper()):
        title = title[len(number.strip()) :].lstrip(" :：|-")
    release = _iso_date(_value_text(block, _RELEASE_LABELS))
    runtime = _MINUTES.search(_value_text(block, _RUNTIME_LABELS))
    directors = _value_text(block, _DIRECTOR_LABELS)
    return MediaMetadata(
        number=_value_text(block, _NUMBER_LABELS).upper(),
        title=title or None,
        actors=film_actors(_actor_names(block)),
        publisher=_value_text(block, _LABEL_LABELS) or None,
        series=_value_text(block, _SERIES_LABELS) or None,
        directors=[n for n in (p.strip() for p in split_outside_brackets(directors, _ACTOR_SEP)) if n],
        runtime=int(runtime[1]) if runtime else None,
        release=release,
        release_digital=release,
        source_url=url,
    )


def _failure(text: str, url: str, number: str) -> SourceError:
    """解析不出时的归类: 页面是别的番号 / 找不到页 = 站内没有; 拦截页、半截页 = 失败 (不当「没有」)."""
    html = Selector(text=text)
    if _info_block(html, number)[1]:
        return SourceError(FailureReason.NOT_FOUND, detail=url)
    if (reason := classify_block(text)) is not None:
        return SourceError(reason, detail="详情页不完整或是出错页", url=url)
    headings = " ".join(html.xpath("//title//text() | //h1//text()").getall())
    if any(mark in headings for mark in _NOT_FOUND_MARKS):
        return SourceError(FailureReason.NOT_FOUND, detail=url)
    return SourceError(FailureReason.EMPTY_RESPONSE, detail="详情页不完整或是出错页", url=url)


class AvWikiDbCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空名单."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AVWIKIDB,
            base_url="https://avwikidb.com",
            needs_browser=True,
            solver_only=True,
            persist_clearance=True,
            solver_fresh_session=True,
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.ACTORS}),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return page_url(self.base_url, query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        url = page_url(self.base_url, query.number)
        if url is None:
            return None
        with capture_detail():
            return await self._load(url, query.number)

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return page_url(self.base_url, query.number)

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 离线重新解析走这里: 番号取网址里的.
        with capture_detail():
            return await self._load(url, url.rstrip("/").rsplit("/", 1)[-1])

    async def _load(self, url: str, number: str) -> MediaMetadata:
        try:
            text = await self.client.get_html(url)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                raise SourceError(FailureReason.NOT_FOUND, detail=url) from exc
            raise
        parsed = parse_work_page(text, url, number)
        if parsed is None:
            raise _failure(text, url, number)
        return parsed
