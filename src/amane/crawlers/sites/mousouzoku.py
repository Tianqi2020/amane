"""妄想族系官网 mousouzoku-av.com (妄想族 / エマニエル / AVS collector's 三集团, 数百个厂牌共用一个站).

详情 ``/works/detail/<小写品番无横线>/``, UTF-8. 不存在的品番 302 到 ``/404.html``: 不跟随重定向, 当作未命中
(跟随会多发一次请求, 取回的 404 页也没有作品信息).

字段: メーカー (studio) / ジャンル / 発売日 / 出演者 / 収録時間 / 品番; 没有导演、系列. 页面品番带 DMM 式前缀
(``33dpmx001``), 番号以地址里的写法为准 (``DPMX-001``).
封面 ``contents/works/<前缀>/<品番>/<品番>pl.jpg`` 是横版全封, 写 thumb (``pt.jpg`` 是小图, 不用); 剧照是
``…jp-NN.jpg`` (``js-NN`` 是缩略图); 预告 ``data-movie-path`` 是 DMM 的 mp4 文件地址.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, RequestError, SourceError
from ..base import Crawler, CrawlerProfile
from ..http import capture_response
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import MOUSOUZOKU_PREFIXES
from ..parsing import extract_all_texts, extract_text, prefix_digits

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
_SLUG = re.compile(r"/works/detail/([a-z]+)(\d+)/?$")
#: 站点品番的数字至少 3 位 (``usba094`` / ``herk001``).
_DIGITS = 3
_MINUTES = re.compile(r"\d+")


def page_slug(number: str) -> str | None:
    """番号 → 站内写法 (小写, 无横线, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).lower()}{match.group(2).zfill(_DIGITS)}"


def _field(label: str) -> str:
    """作品信息 ``<dt>标签</dt><dd>值</dd>`` 的 ``dd`` 路径."""
    return f'//dl[contains(@class,"bx-info")]/dt[normalize-space()="{label}"]/following-sibling::dd[1]'


class MousouzokuCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.MOUSOUZOKU,
            studio_official=True,
            base_url="https://www.mousouzoku-av.com",
            number_prefixes=MOUSOUZOKU_PREFIXES,
            # 首页 ``/`` 是「18歳以上ですか?」年龄页, 刮削走的详情页不经它; 探 ``/top/`` (年龄页「はい」按钮的目标). (fork)
            probe_path="/top/",
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        slug = page_slug(query.number)
        if slug is None:
            return None
        return f"{self.base_url}/works/detail/{slug}/"

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        try:
            # (fork) 直连看状态码认「没有这部」; 被 Cloudflare 质询时改经 get_html (浏览器 / 过盾).
            resp = await self.client.request_or_escalate(url, allow_redirects=False)
        except RequestError as exc:
            # 真实通道对 4xx / 5xx 抛错而不是返回响应: 404 是站点明确答复「没有这部」(照原样上报 NOT_FOUND), 其余失败照旧上报.
            if exc.reason is FailureReason.NOT_FOUND:
                self.logger.info("not found", url=url, status=exc.http_status)
            raise
        if resp is None:
            return await self._scrape_rendered(url)
        capture_response(
            method="GET",
            url=url,
            final_url=str(resp.url) if resp.url else None,
            http_status=resp.status_code,
            content_type=resp.headers.get("Content-Type"),
            body=bytes(resp.content),
        )
        # 未命中是 302 → /404.html (通道对带 Location 的 3xx 直接返回响应); 重定向不是作品页, 目标记进日志.
        if resp.status_code >= 300:
            location = resp.headers.get("Location")
            self.logger.info("not a work page", url=url, status=resp.status_code, location=location)
            # (fork) 只有跳到 404 页算「没有」; 跳到别处 (维护页 / 年龄页) 按暂时失败, 会再试.
            if location and urlsplit(location).path.endswith("/404.html"):
                raise SourceError(FailureReason.NOT_FOUND, http_status=resp.status_code, detail=url)
            raise SourceError(FailureReason.PARSE_ERROR, http_status=resp.status_code, detail="跳转到别处", url=url)
        return self._parse_page(url, resp.text)

    async def _scrape_rendered(self, url: str) -> MediaMetadata | None:
        """(fork) 经 ``get_html`` 取: 看不到状态码, 判定同直连的 200 页 (``_parse_page``)."""
        text = await self.client.get_html(url, age_check=False)
        return self._parse_page(url, text)

    def _parse_page(self, url: str, text: str) -> MediaMetadata | None:
        """(fork) 只有认得出是站点 404 页才算「没有」; 其它没有作品标题的页 (维护页 / 残页 / 年龄页) 按暂时失败, 会再试."""
        html = Selector(text=text)
        if html.xpath('//section[contains(@class,"sect-404")]'):
            self.logger.info("not found", url=url)
            return None
        if not extract_text(html, '//h1[@class="ttl-works"]/text()'):
            raise SourceError(FailureReason.PARSE_ERROR, detail="页面没有作品标题", url=url)
        return self._parse(url, text)

    def _parse(self, url: str, text: str) -> MediaMetadata | None:
        html = Selector(text=text)

        title = extract_text(html, '//h1[@class="ttl-works"]/text()')
        slug = _SLUG.search(url)
        if slug is None:
            return None
        # 站点可能把入参转到相近品番的另一部: 页面自报的品番 (``33dpmx001``, 去掉数字前缀) 须与地址一致, 解析不到也不当作命中.
        page_number = extract_text(html, f"{_field('品番')}//p/text()")
        if prefix_digits(page_number) != (slug.group(1).upper(), int(slug.group(2))):
            self.logger.warning("number mismatch", wanted=slug.group(0), found=page_number or None, url=url)
            return None

        release = extract_text(html, f"{_field('発売日')}//p[@class='tx-btn']/text()") or None
        runtime_match = _MINUTES.search(extract_text(html, f"{_field('収録時間')}//p/text()"))
        cover = extract_text(html, '//div[contains(@class,"bx-pake")]//a/@href')
        previews = extract_all_texts(html, '//div[contains(@class,"area-sample-img")]//a/@href')
        trailer = extract_text(html, '//a[contains(@class,"js-sample-movie-content")]/@data-movie-path')
        plot = "\n".join(extract_all_texts(html, '//p[@class="tx-intro"]//text()'))

        return MediaMetadata(
            number=f"{slug.group(1).upper()}-{slug.group(2)}",
            title=title,
            actors=film_actors(extract_all_texts(html, f"{_field('出演者')}//p[@class='tx-btn']/text()")),
            studio=extract_text(html, f"{_field('メーカー')}//p[@class='tx-btn']/text()") or None,
            release=release,
            release_physical=release,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=extract_all_texts(html, f"{_field('ジャンル')}//p[@class='tx-btn']/text()"),
            plot=plot or None,
            thumb_urls=[urljoin(url, cover)] if cover else [],
            extrafanart=[urljoin(url, p) for p in previews],
            trailer_urls=[trailer] if trailer else [],
            source_url=url,
        )
