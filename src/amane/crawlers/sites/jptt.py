"""(fork) JPTT: 只补封面的兜底来源.

详情页 ``/video/<番号>`` 直达 (大小写不敏感, 站内没有这部片时 HTTP 404, 由 ``RequestError`` 冒泡成「站内没有」), 一部片 1 次请求.
页面有 ``番號`` / ``女優`` / ``標籤`` 三栏与 ``og:image`` 封面 (站内图床, 带时间戳查询串). 标题是改写过的繁体中文, 简介是站方的中文改写,
视频时长是站内转载片源的时长, 都不是官方数据, 不取. 封面只在各站封面都没下到时才用 (``aggregate/cover_rescue``), 身份核对只能比番号与女优,
见 ``aggregate.rescue.ACTOR_MATCH_SOURCES``.
"""

from urllib.parse import urljoin, urlsplit, urlunsplit

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text, is_same_number


class JpttCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JPTT,
            base_url="https://jptt.tv",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.THUMB_URLS}),
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        """详情页地址由番号直接拼出, 不发检索请求; 番号对不对得上由 ``_scrape`` 按页面的 番號 核对."""
        return f"{self.base_url}/video/{query.number}"

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        html = Selector(text=await self.client.get_html(url))
        number = extract_text(html, '//li[contains(text(),"番號")]/span/text()')
        wanted = urlsplit(url).path.rsplit("/", 1)[-1]
        if not number or not is_same_number(number, wanted):
            return None
        image = extract_text(html, '//meta[@property="og:image"]/@content')
        cover = _strip_query(urljoin(self.base_url, image)) if image else ""
        return MediaMetadata(
            number=number,
            actors=film_actors(extract_all_texts(html, '//li[contains(text(),"女優")]/a/text()')),
            thumb_urls=[cover] if cover else [],
            source_url=url,
        )


def _strip_query(url: str) -> str:
    """图床地址的查询串是缓存时间戳 (每次改版都变): 去掉, 同一张图的地址才稳定 (资源按地址去重)."""
    if not url.startswith("http"):
        return ""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
