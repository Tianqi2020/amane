from urllib.parse import urljoin

from parsel import Selector

from ...enums import SiteName
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery
from ..parsing import (
    extract_all_texts,
    extract_text,
    fold_number,
    is_listed_number,
    leading_token,
    matching_number_indexes,
)

# (fork) 商品信息表里「品番」右边的格子; 版式按同表「発売日」的写法推断, 没有对着真实页面核对.
_NUMBER_CELL = '//*[self::td or self::th][starts-with(normalize-space(),"品番")]/following-sibling::td[1]//text()'


class GetchuCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.GETCHU,
            base_url="http://www.getchu.com",
            cookies={"getchu_adalt_flag": "getchu.com", "gc": "gc"},
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = query.number
        search_url = f"{self.base_url}/php/nsearch.phtml?search_keyword={number}&gc=gc"
        text = await self.client.get_html(search_url, cookies=self.cookies)
        if not text:
            return None

        html = Selector(text=text)
        links = html.xpath('//a[contains(@href,"soft.phtml")]')
        urls = [urljoin(self.base_url, link.xpath("@href").get() or "") for link in links]
        titles = ["".join(link.xpath(".//text()").getall()).strip() for link in links]
        if matched := matching_number_indexes([leading_token(t) for t in titles], number):
            return urls[matched[0]]
        # (fork) 列表只给标题, 多半不写品番: 不盲取首条 (Q390). 只有一条时由 ``_fetch`` 按详情页核对; 多条时逐页核对, 都对不上当没找到.
        candidates = list(dict.fromkeys(urls))
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        for url in candidates[: self.SAME_NUMBER_PROBE_LIMIT]:
            with capture_detail():
                page = await self._scrape(url, options)
            if page is not None and self._matches_number(page, query):
                return url
        return None

    def _matches_number(self, result: MediaMetadata, query: SearchQuery) -> bool:
        """(fork) 详情页的品番、标题首词、整个标题 (拿标题当番号的里番目录) 有一个对得上即可."""
        title = result.title or ""
        return (
            is_listed_number(result.number, query.number)
            or is_listed_number(leading_token(title), query.number)
            or fold_number(title) == fold_number(query.number)
        )

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=self.cookies)
        if not text:
            return None

        html = Selector(text=text)

        title = extract_text(html, '//h1[@id="soft-title"]/text()')
        if not title:
            return None

        cover = extract_text(html, '//img[@class="product_img"]/@src')
        if cover and not cover.startswith("http"):
            cover = urljoin(self.base_url, cover)

        release = extract_text(html, '//td[contains(text(),"発売日")]/following-sibling::td/text()')
        studio = extract_text(html, '//td[contains(text(),"ブランド")]/following-sibling::td/a/text()')
        tags = extract_all_texts(html, '//a[contains(@href,"genre")]/text()')

        # (fork) 页面写了品番用品番, 没有时退回标题首词
        number = "".join(html.xpath(_NUMBER_CELL).getall()).strip() or leading_token(title)

        return MediaMetadata(
            number=number,
            title=title,
            studio=studio or None,
            release=release or None,
            tags=tags,
            thumb_urls=[cover] if cover else [],
            source_url=url,
        )
