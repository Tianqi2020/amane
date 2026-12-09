"""ながえスタイル官网 (nagae-style.com).

作品页是 ``/works/<WordPress 数字 ID>/``, ID 与番号无关. 作品类型 ``works`` 没有开放 WP REST
(``/wp-json/wp/v2/types`` 只有 post / page / attachment / wp_block), 因此走站内检索 ``/?s=<番号>`` → 详情页, 两次请求.

站内检索是子串模糊匹配 (``NSPS-001`` 也会命中 ``BNSPS-001``), 所以详情页必须核对品番与查询番号一致, 不一致就换下一个候选
(最多 ``_MAX_CANDIDATES`` 个). 检索结果只在 ``#primary`` 的 ``#works-list`` 内, 侧栏 (新着作品) 的链接不算.

封面: 详情页主图 (``<番号>-01.jpg``) 是正反面合一的横版全封, 给 ``thumb_urls``; 竖版正面 (``<番号>-02.jpg``) 只在
检索结果的缩略图里出现, 给 ``poster_urls``. 详情页的画廊 (640 宽) 是剧照.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urljoin

from parsel import Selector

from ...enums import SiteName
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import NAGAE_PREFIXES
from ..parsing import extract_all_texts, extract_text

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
#: 站点番号的数字至少 3 位 (``NSFS-001`` / ``NGVR-019``).
_DIGITS = 3
#: 一次检索最多逐个核对的候选数, 防止模糊检索把请求数放大.
_MAX_CANDIDATES = 3
_MINUTES = re.compile(r"\d+")


def page_number(number: str) -> str | None:
    """番号 → 站内写法 (大写, 带短横线, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).upper()}-{match.group(2).zfill(_DIGITS)}"


def _identity(number: str) -> tuple[str, int] | None:
    """番号 → (字母前缀, 数字值), 比较时忽略短横线与补零."""
    match = _NUMBER.match(number.strip())
    return (match.group(1).upper(), int(match.group(2))) if match else None


def _info(label_prefix: str) -> str:
    """作品情報表里 ``th`` 以给定文字开头的 ``td`` 路径."""
    return f'//dl[@class="product-info"]//tr[th[starts-with(normalize-space(), "{label_prefix}")]]/td/text()'


class NagaeCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.NAGAE, base_url="https://www.nagae-style.com", number_prefixes=NAGAE_PREFIXES
        )

    @staticmethod
    def _candidates(html: Selector) -> list[tuple[str, str | None]]:
        """检索结果 (详情页地址, 竖版缩略图地址); 只取主列表, 跳过侧栏."""
        found: list[tuple[str, str | None]] = []
        for item in html.xpath('//div[@id="primary"]//ul[@id="works-list"]/li[contains(@class,"item")]'):
            href = item.xpath('.//dt[@class="title"]/a/@href').get()
            if href:
                found.append((href, item.xpath('.//div[@class="thumb"]//img/@src').get()))
        return found

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = page_number(query.number)
        if number is None:
            return None
        html = Selector(text=await self.client.get_html(f"{self.base_url}/?s={quote(number)}"))
        candidates = self._candidates(html)
        return candidates[0][0] if candidates else None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return self._parse(await self.client.get_html(url), url, poster=None)

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        """检索 → 逐个核对详情页品番; 核对要读详情页, 所以检索与取页合在一个流程里, 避免同一页取两次."""
        number = page_number(query.number)
        wanted = _identity(query.number)
        if number is None or wanted is None:
            return None
        search = Selector(text=await self.client.get_html(f"{self.base_url}/?s={quote(number)}"))
        for url, poster in self._candidates(search)[:_MAX_CANDIDATES]:
            result = self._parse(await self.client.get_html(url), url, poster=poster, wanted=wanted)
            if result is not None:
                return result
        self.logger.warning("search miss", number=query.number)
        return None

    def _parse(
        self, text: str, url: str, *, poster: str | None, wanted: tuple[str, int] | None = None
    ) -> MediaMetadata | None:
        html = Selector(text=text)
        title = extract_text(html, '//div[@id="product-detail"]//div[@class="product-title"]/h2/text()')
        if not title:
            return None

        # 品番栏有「品番（セル）」与「品番（レンタル）」等; 查询号对上其中任一个即算同一部, 展示取对上的那个.
        numbers = extract_all_texts(html, _info("品番"))
        matched = next((n for n in numbers if wanted is None or _identity(n) == wanted), None)
        if matched is None:
            return None

        actors = extract_all_texts(html, '//dl[@class="product-actress"]//a/text()')
        tags = extract_all_texts(html, '//dl[@class="product-genre"]//a/text()')
        plot = "\n".join(
            line
            for paragraph in html.xpath('//div[@class="product-desc"]/p')
            if (line := "".join(paragraph.xpath(".//text()").getall()).strip())
        )
        physical = extract_text(html, _info("セル発売日")) or None
        digital = extract_text(html, _info("配信日")) or None
        runtime_match = _MINUTES.search(extract_text(html, _info("作品の長さ")))
        cover = extract_text(
            html, '//div[@class="product-artwork"]//a/@href', '//div[@class="product-artwork"]//img/@src'
        )
        gallery = extract_all_texts(html, '//div[contains(@class,"psgal")]//figure//a/@href')
        trailer = extract_text(html, '//dl[contains(@class,"product-sample")]//iframe/@src')

        return MediaMetadata(
            number=matched,
            title=title,
            actors=film_actors(actors),
            studio="ながえスタイル",
            release=physical or digital,
            release_physical=physical,
            release_digital=digital,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=tags,
            plot=plot or None,
            poster_urls=[urljoin(url, poster)] if poster else [],
            thumb_urls=[urljoin(url, cover)] if cover else [],
            extrafanart=[urljoin(url, g) for g in gallery],
            trailer_urls=[trailer] if trailer else [],
            source_url=url,
        )
