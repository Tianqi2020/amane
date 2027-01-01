"""AV-wiki (av-wiki.net) 作品页: 兜底来源 (第三段), 查「这部片的 AV 女优是谁」一类的缺口.

站点直连可达 (LiteSpeed, 无 Cloudflare), robots 只禁 ``/wp-admin/``. 作品页网址就是番号: ``/<番号小写带横杠>/`` (例 ``/huntc-024/``),
不存在返回 404. 页面结构:

- ``<dl class="dltable">`` 里 ``<dt>メーカー</dt><dd>`` / ``レーベル`` / ``AV女優名`` (``<a rel="tag">`` 一人一个) / ``メーカー品番`` /
  ``FANZA品番`` / ``配信開始日``; 没有简介与时长.
- 标题在 ``.blockquote-like p``, 形如「【HUNTC-024】标题」; 封面 ``.article-thumbnail img`` 是 DMM 图床的 pl 图 (带 ``?f=webp``).

网址有两种写法: 第一种 ``/ipx-193/`` (小写加短横线), 站上一部分作品用 FANZA 品番写法 ``/ipx00193/`` (字母加 5 位数字), 按第一种拼就 404
(``scraping.avwiki_alt_slug``, 默认开: 第一种打不开 / 页面不存在时再试第二种, 多一次请求; 不用站内搜索 ``/?s=``).
メーカー品番必须与查询番号规范化后相等才算命中, 否则按「查无此片」处理. 站点只有 DMM / FANZA 配信片的条目, 女优名单都是女优.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, override

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError
from ...parsing.actor_name import split_outside_brackets
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..host_gate import paced, site_interval
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from .avbase import work_key
from .dmm_cdn import image_candidates, poster_candidates

if TYPE_CHECKING:
    from parsel import SelectorList

HOST = "av-wiki.net"
MIN_INTERVAL = 5.0
"""同一主机相邻请求的最小间隔 (秒)."""

_ACTOR_SEP = re.compile(r"[/、]")
_NUMBER_SPLIT = re.compile(r"^(\d*[a-z]+)[-_ ]?(\d+)$")
_TITLE_PREFIX = re.compile(r"^\s*[【\[]\s*[^】\]]+\s*[】\]]\s*")


def page_url(base_url: str, number: str) -> str | None:
    """番号 → 作品页网址 (``/huntc-024/``); 拆不出「字母 + 数字」两部分返回 ``None``."""
    match = _NUMBER_SPLIT.match(number.strip().lower())
    if match is None:
        return None
    return f"{base_url}/{match.group(1)}-{match.group(2)}/"


_ALT_SLUG: ContextVar[bool] = ContextVar("avwiki_alt_slug", default=True)


@contextmanager
def alt_slug(enabled: bool) -> Generator[None]:
    """这次聚合是否在第一种网址写法打不开时再试 FANZA 品番写法 (``scraping.avwiki_alt_slug``)."""
    token = _ALT_SLUG.set(enabled)
    try:
        yield
    finally:
        _ALT_SLUG.reset(token)


def alt_slug_enabled() -> bool:
    return _ALT_SLUG.get()


def page_urls(base_url: str, number: str, *, alt: bool = True) -> list[str]:
    """番号 → 要依次试的作品页网址: 先 ``/huntc-024/``, ``alt`` 时再 ``/huntc00024/`` (FANZA 品番写法: 字母加至少 5 位数字); 拆不出返回空表."""
    match = _NUMBER_SPLIT.match(number.strip().lower())
    if match is None:
        return []
    urls = [f"{base_url}/{match.group(1)}-{match.group(2)}/"]
    if alt:
        urls.append(f"{base_url}/{match.group(1)}{match.group(2).zfill(5)}/")
    return urls


def _dd(dl: SelectorList[Selector], label: str) -> SelectorList[Selector]:
    return dl.xpath(f'./dt[normalize-space()="{label}"]/following-sibling::dd[1]')


def _dd_text(dl: SelectorList[Selector], label: str) -> str:
    return " ".join(part.strip() for part in _dd(dl, label).xpath(".//text()").getall() if part.strip())


_COVER_FOLDER = re.compile(r"/([^/]+)/[^/]+\.jpg$", re.IGNORECASE)
_CID_TAIL = re.compile(r"([a-z]+)(\d+)[a-z]*$")


def _other_work_cover(cover: str, number: str) -> bool:
    """(fork) 封面的 DMM 图床文件夹是同一字母段的别的编号 (页面挂错了图): 不收. 字母段不同的认不准, 照收."""
    folder = _COVER_FOLDER.search(cover)
    mine = _NUMBER_SPLIT.match(number.strip().lower())
    if folder is None or mine is None:
        return False
    theirs = _CID_TAIL.search(folder[1].lower())
    if theirs is None or theirs[1] != mine[1].lstrip("0123456789"):
        return False
    return not str(int(theirs[2])).endswith(str(int(mine[2])))


def parse_work_page(text: str, url: str) -> MediaMetadata | None:
    """作品页 → 元数据; 没有概要表或品番时返回 ``None`` (品番与查询番号是否相符由调用方核对)."""
    html = Selector(text=text)
    dl = html.xpath('//dl[contains(@class,"dltable")]')
    if not dl:
        return None
    dl = dl[:1]
    number = _dd_text(dl, "メーカー品番")
    if not number:
        return None
    title = _TITLE_PREFIX.sub("", " ".join(html.xpath('//div[contains(@class,"blockquote-like")]/p//text()').getall()))
    names = [n.strip() for n in _dd(dl, "AV女優名").xpath(".//a/text()").getall() if n.strip()]
    if not names:
        names = [n.strip() for n in split_outside_brackets(_dd_text(dl, "AV女優名"), _ACTOR_SEP) if n.strip()]
    maker = _dd_text(dl, "メーカー")
    label = _dd_text(dl, "レーベル")
    release = _dd_text(dl, "配信開始日")
    series = _dd_text(dl, "シリーズ")  # (fork)
    fanza = _dd_text(dl, "FANZA品番")
    cover = (html.xpath('//div[contains(@class,"article-thumbnail")]//img/@src').get() or "").split("?", 1)[0]
    if _other_work_cover(cover, number):
        cover = ""
    return MediaMetadata(
        number=number.strip().upper(),
        title=title.strip() or None,
        actors=film_actors(names),
        studio=maker or None,
        publisher=label or None,
        series=series or None,
        release=release or None,
        release_digital=release or None,
        thumb_urls=image_candidates(cover) if cover else [],
        poster_urls=poster_candidates(cover) if cover else [],
        external_id=fanza or None,
        source_url=url,
    )


class AvWikiCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AVWIKI,
            base_url="https://av-wiki.net",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.RELEASE,
                    MetadataField.ACTORS,
                    MetadataField.STUDIO,
                    MetadataField.PUBLISHER,
                    MetadataField.SERIES,
                    MetadataField.POSTER_URLS,
                    MetadataField.THUMB_URLS,
                }
            ),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return page_url(self.base_url, query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._fetch_detail(query, options)

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        urls = page_urls(self.base_url, query.number, alt=alt_slug_enabled())
        if not urls:
            return None
        for url in urls[:-1]:
            try:
                return await self._load(url, query.number)
            except SourceError as exc:
                if exc.reason is not FailureReason.NOT_FOUND:
                    raise  # 只有「站内查无此片」才换写法再试
        return await self._load(urls[-1], query.number)

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return page_url(self.base_url, query.number)

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._load(url, None)

    async def _load(self, url: str, number: str | None) -> MediaMetadata:
        """取页并解析; 404、解析不出概要表、页面品番与查询番号 (规范化后) 不等都是「站内查无此片」."""
        try:
            text = await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.AVWIKI, MIN_INTERVAL),
                lambda: self.client.get_html(url, cookies=self.cookies),
            )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                raise SourceError(FailureReason.NOT_FOUND, detail=url) from exc
            raise
        parsed = parse_work_page(text, url)
        if parsed is None or (number is not None and work_key(parsed.number) != work_key(number)):
            raise SourceError(FailureReason.NOT_FOUND, detail=url)
        return parsed
