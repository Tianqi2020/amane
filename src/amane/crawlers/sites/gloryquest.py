"""グローリークエスト官网 (gloryquest.tv).

商品页 ``/item.php?id=<大写番号带短横线>`` 是静态 UTF-8 页面; R18 弹窗只在前端, HTML 完整. 不存在的番号回 200,
但标题 / 品番 / 简介全空 (封面退化成 ``/package/800/.jpg``), 因此按标题与品番为空判定不存在.
站内也查不到旧作 (``GVH-001`` 即为空页).

封面 ``/package/800/<小写无横线>.jpg`` 是正反面合一的横版全封 (点击只是放大同一张图, 没有单独的背面地址),
没有竖版正面, 因此只给 ``thumb_urls``. 无剧照、无预告.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, SourceError
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import GLORYQUEST_PREFIXES
from ..parsing import extract_all_texts, extract_text, prefix_digits

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
#: 站点番号的数字至少 3 位 (``GVH-801``).
_DIGITS = 3


def page_number(number: str) -> str | None:
    """番号 → 站内写法 (大写, 带短横线, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).upper()}-{match.group(2).zfill(_DIGITS)}"


def _field(label: str) -> str:
    """商品信息里 ``<dt><span>标签</span></dt><dd>值</dd>`` 的 ``dd`` 路径 (``dd`` 是 ``dt`` 的兄弟)."""
    return f'//dt[span[normalize-space()="{label}"]]/following-sibling::dd[1]'


class GloryQuestCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.GLORYQUEST,
            studio_official=True,
            base_url="https://www.gloryquest.tv",
            number_prefixes=GLORYQUEST_PREFIXES,
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = page_number(query.number)
        if number is None:
            return None
        return f"{self.base_url}/item.php?id={number}"

    @staticmethod
    def _is_empty_template(html: Selector) -> bool:
        """空模板页的正面特征: 有「品番」行但值为空, 且封面地址退化成没有文件名的 ``/package/800/.jpg``."""
        has_row = bool(html.xpath('//dt[span[normalize-space()="品番"]]'))
        cover = extract_text(html, '//div[@class="package"]//img/@src')
        return has_row and cover.endswith("/package/800/.jpg")

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url)
        html = Selector(text=text)

        title = extract_text(html, '//h1[@itemprop="name"]/text()')
        number = extract_text(html, f"{_field('品番')}/text()")
        if not title and not number and self._is_empty_template(html):
            # 站里没有的番号也回 200 的空模板页: 品番那一行在、值是空的, 标题也空, 封面退化成 /package/800/.jpg (台账 Q216)
            raise SourceError(FailureReason.NOT_FOUND, detail="站内没有这部片 (空模板页)", url=url)
        if not title or not number:
            return None  # 其它缺关键字段的页面 (改版、被拦的页面等): 仍算解析失败
        # 站点可能把入参转到相近番号的另一部: 页面自报的品番须与请求的一致.
        wanted = url.rsplit("=", 1)[-1]
        if prefix_digits(number) != prefix_digits(wanted):
            self.logger.warning("number mismatch", wanted=wanted, found=number, url=url)
            return None

        actors = extract_all_texts(html, '//p[span[@class="mds"][normalize-space()="出演"]]/a/text()')
        release = extract_text(html, f"{_field('発売日')}/text()") or None
        runtime_match = re.search(r"\d+", extract_text(html, f"{_field('収録時間')}/text()"))
        series = extract_text(html, f"{_field('シリーズ')}//a/text()") or None
        tags = extract_all_texts(html, f"{_field('ジャンル')}//a/text()")
        directors = extract_all_texts(html, f"{_field('監督')}//a/text()", f"{_field('監督')}/text()")
        plot = "\n".join(extract_all_texts(html, '//p[@itemprop="description"]//text()'))
        cover = extract_text(html, '//div[@class="package"]//img/@src')

        return MediaMetadata(
            number=number.upper(),
            title=title,
            actors=film_actors(actors),
            studio="グローリークエスト",
            release=release,
            release_physical=release,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=tags,
            series=series,
            directors=directors,
            plot=plot or None,
            thumb_urls=[urljoin(url, cover)] if cover else [],
            source_url=url,
        )
