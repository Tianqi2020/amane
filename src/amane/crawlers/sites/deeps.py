"""DEEP'S 官网 (deeps.net).

作品页 ``/item/detail.php?<小写番号带短横线>`` 是静态 UTF-8 页面, 无年龄墙. 不存在的番号同样回 200,
正文是「この商品は廃盤もしくは存在しません」且没有作品信息表 ``table.t1``, 因此以信息表判定存在.

出演栏多数作品写的是企划描述 (「本物素人娘50人」), 少数写真名; 描述 (带数字、○, 或以称呼 / 人数结尾) 不进 ``actors``.
监督栏写导演名, 进 ``directors``.
封面 ``img/<前缀>/<番号>.jpg`` 是正反面合一的横版全封, 站内没有单独的竖版正面, 因此只给 ``thumb_urls``.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, SourceError
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..number_prefix_data import DEEPS_PREFIXES
from ..parsing import extract_all_texts, extract_text, prefix_digits

#: 番号 → (字母前缀, 数字); 开头的数字段 (素人系代码) 本站没有, 不收.
_NUMBER = re.compile(r"^([a-z]+)[\s_-]*(\d+)$", re.IGNORECASE)
#: 作品页品番栏 ``DVDMS-026 / 2,980 円（税抜）``.
_PAGE_NUMBER = re.compile(r"([A-Z]+-\d+)")
#: 站点番号的数字至少 3 位 (``dvmm-453`` / ``mmgo-020``).
_DIGITS = 3
_MISSING_NOTICE = "廃盤もしくは存在しません"
#: 出演栏里的企划描述与素人称呼: 带数字或 ○, 或以称呼 / 人数结尾 (「女優2名」「○○さん」「カップル4組」).
_NOT_A_PERSON = re.compile(r"[0-9０-９○●]|企画|(?:さん|ちゃん|くん|[名人組])$")


def page_slug(number: str) -> str | None:
    """番号 → 站内写法 (小写, 带短横线, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).lower()}-{match.group(2).zfill(_DIGITS)}"


def _row(label: str) -> str:
    """作品信息表里 ``<th>标签</th><td>…</td>`` 的 ``td`` 路径."""
    return f'//table//tr[th[normalize-space()="{label}"]]/td'


class DeepsCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.DEEPS, studio_official=True, base_url="https://deeps.net", number_prefixes=DEEPS_PREFIXES
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        slug = page_slug(query.number)
        if slug is None:
            return None
        return f"{self.base_url}/item/detail.php?{slug}"

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url)
        html = Selector(text=text)

        # 废盘 / 不存在的页面没有作品信息表.
        if not html.xpath('//table[@class="t1"]'):
            if _MISSING_NOTICE in text:  # 站点明说「废盘或不存在」才是查无此片; 别的页面形态仍算解析失败
                raise SourceError(FailureReason.NOT_FOUND, detail="站内没有这部片 (廃盤もしくは存在しません)", url=url)
            return None
        title = extract_text(html, "//main//h1/text()")
        if not title:
            return None

        number_text = extract_text(html, f"{_row('品番/価格')}/text()")
        found = _PAGE_NUMBER.search(number_text.upper())
        # 站点可能把入参转到相近番号的另一部: 页面自报的品番须与请求的一致, 解析不到也不当作命中.
        wanted = url.rsplit("?", 1)[-1]
        if found is None or prefix_digits(found.group(1)) != prefix_digits(wanted):
            self.logger.warning("number mismatch", wanted=wanted, found=found.group(1) if found else None, url=url)
            return None
        number = found.group(1)

        release = extract_text(html, f"{_row('発売日')}/text()") or None
        runtime_match = re.search(r"\d+", extract_text(html, f"{_row('収録時間')}/text()"))
        series = extract_all_texts(html, f"{_row('シリーズ')}//a/text()")
        tags = extract_all_texts(html, f"{_row('カテゴリ')}//a/text()")
        plot = "\n".join(extract_all_texts(html, '//div[@class="item_content"]//p//text()'))

        cast = extract_all_texts(html, f"{_row('出演')}//a/text()")
        directors = extract_all_texts(html, f"{_row('監督')}//a/text()")

        cover = extract_text(html, '//figure[@class="jacket"]//img/@src')
        previews = extract_all_texts(html, '//ul[@class="sample_img"]//img/@src')

        return MediaMetadata(
            number=number,
            title=title,
            studio="ディープス",
            release=release,
            release_physical=release,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=tags,
            actors=[FilmActor(name=name) for name in cast if not _NOT_A_PERSON.search(name)],
            directors=directors,
            series=series[0] if series else None,
            plot=plot or None,
            thumb_urls=[urljoin(url, cover)] if cover else [],
            extrafanart=[urljoin(url, preview) for preview in previews],
            source_url=url,
        )
