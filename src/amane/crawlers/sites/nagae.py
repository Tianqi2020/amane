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
import time
from urllib.parse import quote, urljoin

from parsel import Selector

from ...enums import SiteName
from ...utils.dates import normalize_calendar_date
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import NAGAE_PREFIXES
from ..parsing import extract_all_texts, extract_text, prefix_digits

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
#: 站点番号的数字至少 3 位 (``NSFS-001`` / ``NGVR-019``).
_DIGITS = 3
#: 一次检索最多逐个核对的候选数, 防止模糊检索把请求数放大.
_MAX_CANDIDATES = 3
_MINUTES = re.compile(r"\d+")
_WORK_URL = re.compile(r"/works/\d+/?$")


def page_number(number: str) -> str | None:
    """番号 → 站内写法 (大写, 带短横线, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).upper()}-{match.group(2).zfill(_DIGITS)}"


def _info(label_prefix: str) -> str:
    """作品情報表里 ``th`` 以给定文字开头的 ``td`` 路径."""
    return f'//dl[@class="product-info"]//tr[th[starts-with(normalize-space(), "{label_prefix}")]]/td/text()'


class NagaeCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.NAGAE, base_url="https://www.nagae-style.com", number_prefixes=NAGAE_PREFIXES
        )

    def _candidates(self, html: Selector, wanted: tuple[str, int]) -> list[tuple[str, str | None]]:
        """检索结果 (详情页地址, 竖版缩略图地址); 只取主列表 (跳过侧栏) 里指向 ``/works/<数字>/`` 的链接.

        缩略图文件名 (``NSFS-001-02.jpg``) 或 DMM 试看 cid (``nsfs00001``) 与查询的前缀与数值一致者排在前面, 其余保持
        原序; 模糊检索的命中排序不可信, 不先排就会把正确的第 4 个候选挤出 ``_MAX_CANDIDATES``.
        """
        matched: list[tuple[str, str | None]] = []
        others: list[tuple[str, str | None]] = []
        for item in html.xpath('//div[@id="primary"]//ul[@id="works-list"]/li[contains(@class,"item")]'):
            href = item.xpath('.//dt[@class="title"]/a/@href').get() or ""
            link = urljoin(self.base_url + "/", href)
            if not _WORK_URL.search(link):
                continue
            thumb = item.xpath('.//div[@class="thumb"]//img/@src').get()
            hints = [*item.xpath('.//a[contains(@href,"cid=")]/@href').re(r"cid=([A-Za-z0-9_]+)")]
            if thumb:
                hints.append(thumb.rsplit("/", 1)[-1].rsplit(".", 1)[0].removesuffix("-02").removesuffix("-01"))
            (matched if any(prefix_digits(h) == wanted for h in hints) else others).append((link, thumb))
        return [*matched, *others]

    async def _find(self, query: SearchQuery) -> MediaMetadata | None:
        """检索 → 逐个核对详情页品番, 返回核对通过的结果 (检索命中不构成确认). 核对要读详情页, 所以结果就在这里解析好,
        同一页不取两次; 中间结果只在本次调用的局部变量里, 实例不留跨查询的状态."""
        number = page_number(query.number)
        wanted = prefix_digits(query.number)
        if number is None or wanted is None:
            return None
        search = Selector(text=await self.client.get_html(f"{self.base_url}/?s={quote(number)}"))
        for url, poster in self._candidates(search, wanted)[:_MAX_CANDIDATES]:
            result = self._parse(await self.client.get_html(url), url, poster=poster, wanted=wanted)
            if result is not None:
                return result
        return None

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._fetch_detail(query, options)

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        t0 = time.monotonic()
        result = await self._find(query)
        if result is None:
            self.logger.warning("search miss", number=query.number)
            return None
        self.logger.info("search hit", number=query.number, url=result.source_url)
        self.logger.info(
            "scrape ok", number=query.number, title=result.title, duration_s=round(time.monotonic() - t0, 2)
        )
        return result

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        result = await self._find(query)
        return result.source_url if result else None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return self._parse(await self.client.get_html(url), url, poster=None)

    def _parse(
        self, text: str, url: str, *, poster: str | None, wanted: tuple[str, int] | None = None
    ) -> MediaMetadata | None:
        html = Selector(text=text)
        title = extract_text(html, '//div[@id="product-detail"]//div[@class="product-title"]/h2/text()')
        if not title:
            return None

        # 品番栏有「品番（セル）」与「品番（レンタル）」等; 查询号对上其中任一个即算同一部, 展示取对上的那个.
        numbers = extract_all_texts(html, _info("品番"))
        matched = next((n for n in numbers if wanted is None or prefix_digits(n) == wanted), None)
        if matched is None:
            return None

        actors = extract_all_texts(html, '//dl[@class="product-actress"]//a/text()')
        tags = extract_all_texts(html, '//dl[@class="product-genre"]//a/text()')
        plot = "\n".join(
            line
            for paragraph in html.xpath('//div[@class="product-desc"]/p')
            if (line := "".join(paragraph.xpath(".//text()").getall()).strip())
        )
        # 先各自规范化再回退: 原文是「未定」之类时不能压住另一个有效日期.
        physical = normalize_calendar_date(extract_text(html, _info("セル発売日"))) or normalize_calendar_date(
            extract_text(html, _info("レンタル開始日"))
        )
        digital = normalize_calendar_date(extract_text(html, _info("配信日")))
        runtime_match = _MINUTES.search(extract_text(html, _info("作品の長さ")))
        cover = extract_text(
            html, '//div[@class="product-artwork"]//a/@href', '//div[@class="product-artwork"]//img/@src'
        )
        gallery = extract_all_texts(html, '//div[contains(@class,"psgal")]//figure//a/@href')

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
            source_url=url,
        )
