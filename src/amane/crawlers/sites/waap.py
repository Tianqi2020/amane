"""WAAP (ワープエンタテインメント集団: WAAP / ドリームチケット / NON / 光夜蝶 / WAAPサロン 等) 官网 waap.co.jp.

页面是 Shift-JIS. 站点前面是 CloudFront, 缓存键忽略查询串, 所以不同番号必须靠路径区分: 在路径后追加
``PATH_INFO`` (检索用番号本身, 详情用 itemcode), 同一番号的 URL 恒定, 缓存友好.

itemcode 不统一 (``1DT-VDD050`` / ``DTSL001`` / ``ECB173``), 因此先检索 (``key01`` 按无横线番号检索, 站内会匹配带
``1DT-`` 前缀的 itemcode), 在结果里取字母前缀与数值都与查询一致的 itemcode, 再取详情: 每部 2 次请求.
不存在的番号回 200, 详情页没有「品番」栏, 检索结果为空.

字段: 站点只有「発売月」(年月), 没有日期, 无法写成完整日期, 因此不写 release. 出演者 / 監督 / シリーズ / メーカー /
ブランド / レーベル / ジャンル / 収録時間 / 品番 按栏位读取; ``---`` 是空值占位.
封面 ``/hskhsk/itbig/<code>.jpg`` 是竖版正面 (168x238) 写 poster; ``/hskhsk/itsub/<code>.jpg`` 是正反面合一的横版全封
(1000x673) 写 thumb; 剧照在 ``/hskhsk/SampleBImg/<code>_NN.jpg``. 忽略 Set-Cookie.
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urljoin

from parsel import Selector

from ...enums import SiteName
from ..base import Crawler, CrawlerProfile
from ..host_gate import paced
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import WAAP_PREFIXES
from ..parsing import extract_all_texts, is_listed_number

_ENCODING = "cp932"
HOST = "www.waap.co.jp"
DEFAULT_RATE = 2.0
"""拿不到站点设置时的限速 (次/秒), 同 ``SiteConfig`` 类默认."""
#: 查询番号 → (字母前缀, 数值); 站内 itemcode 的 ``1DT-`` 之类前缀不计.
_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
_ITEMCODE = re.compile(r"^(?:\d+[A-Za-z]+-)?([A-Za-z]+)(\d+)$")
_LABEL = re.compile(r"^(.+?)\s*：\s*(.*)$", re.DOTALL)
_MINUTES = re.compile(r"\d+")
#: 站点的空值占位.
_NO_VALUE = "---"
#: 站内每部都带的管理类标签, 不是内容类型.
_ADMIN_TAGS = frozenset({"アダルト", "現行商品"})


def _identity(pattern: re.Pattern[str], text: str) -> tuple[str, int] | None:
    match = pattern.match(text.strip())
    return (match.group(1).upper(), int(match.group(2))) if match else None


def _display_number(code: str) -> str:
    """站内品番 → 与其它站一致的写法: 去掉 ``1DT-`` 之类前缀, 字母与数字间补短横线 (``1DT-SWD001`` → ``SWD-001``)."""
    match = _ITEMCODE.match(code.strip())
    return f"{match.group(1).upper()}-{match.group(2)}" if match else code.strip()


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _real(values: list[str]) -> list[str]:
    return [v for v in values if v and v != _NO_VALUE]


class WaapCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WAAP, studio_official=True, base_url="https://www.waap.co.jp", number_prefixes=WAAP_PREFIXES
        )

    async def _page(self, url: str) -> str:
        """经主机门取页: 同一主机的请求串行, 间隔按站点设置的 ``rate_limit``."""
        rate = (self.config.rate_limit if self.config else None) or DEFAULT_RATE
        return await paced(self.client, HOST, 1 / rate, lambda: self.client.get_html(url, encoding=_ENCODING))

    def _matches_number(self, result: MediaMetadata, query: SearchQuery) -> bool:
        """(fork) 站内品番带 ``1DT-`` 之类前缀, 两边按同一写法比."""
        return is_listed_number(result.number, _display_number(query.number))

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        wanted = _identity(_NUMBER, query.number)
        if wanted is None:
            return None
        key = f"{wanted[0]}{wanted[1]:03d}"
        text = await self._page(f"{self.base_url}/work/search.php/{key}?key01={key}&key02=&onrls=new&limit=15&pg=1")
        html = Selector(text=text)
        for href in html.xpath('//*[@id="item_list_box"]//a/@href').getall():
            found = re.search(r"itemcode=([A-Za-z0-9-]+)", href)
            if found and _identity(_ITEMCODE, found.group(1)) == wanted:
                code = found.group(1)
                return f"{self.base_url}/work/item.php/{quote(code)}?itemcode={quote(code)}"
        return None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        html = Selector(text=await self._page(url))

        # 栏位: 每个 li 是「标签 ： 值」, 多值栏位的值是链接.
        fields: dict[str, tuple[str, list[str]]] = {}
        for item in html.xpath('//ul[contains(@class,"title_shosai")]/li'):
            match = _LABEL.match(_clean("".join(item.xpath(".//text()").getall())))
            if match:
                anchors = extract_all_texts(item, ".//a/text()")
                fields[match.group(1)] = (match.group(2), anchors)

        number = fields.get("品番", ("", []))[0]
        if not number or number == _NO_VALUE:
            return None
        # 检索已按 itemcode 核对过一次; 详情页自报的品番 (``1DT-VDD050`` / ``DTSL001``) 再核一次.
        wanted = re.search(r"itemcode=([A-Za-z0-9-]+)", url)
        if wanted is None or _identity(_ITEMCODE, number) != _identity(_ITEMCODE, unquote(wanted.group(1))):
            self.logger.warning("number mismatch", url=url, found=number)
            return None

        title = _clean(" ".join(html.xpath('//ul[@id="pan_list"]/li[last()]//text()').getall()))
        if not title:
            return None

        def text(label: str) -> str:
            value = fields.get(label, ("", []))[0]
            return "" if value == _NO_VALUE else value

        def links(label: str) -> list[str]:
            return _real(fields.get(label, ("", []))[1])

        runtime_match = _MINUTES.search(text("収録時間"))
        poster = extract_first(html, '//li[contains(@class,"title_img")]//img/@src')
        full = extract_first(html, '//li[contains(@class,"title_img")]/a/@href')
        samples = extract_all_texts(html, '//ul[contains(@class,"samplepicture_list")]//a/@href')
        label = text("レーベル")
        return MediaMetadata(
            number=_display_number(number),
            title=title,
            actors=film_actors(links("出演者")),
            studio=text("メーカー") or None,
            publisher=label or text("ブランド") or None,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=[t for t in links("ジャンル") if t not in _ADMIN_TAGS],
            series=(links("シリーズ") or [None])[0],
            directors=links("監督"),
            poster_urls=[urljoin(url, poster)] if poster else [],
            thumb_urls=[urljoin(url, full)] if full else [],
            extrafanart=[urljoin(url, s) for s in samples],
            source_url=url,
        )


def extract_first(html: Selector, xpath: str) -> str:
    return (html.xpath(xpath).get() or "").strip()
