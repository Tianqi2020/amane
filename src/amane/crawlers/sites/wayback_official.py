"""网页存档里的片商官网旧页 (兜底来源, 第三段).

官网也会删下架片的作品页 (Will 集团官网实测 2021 年的片已 404), 但网页存档里常有当年的快照.
网址的拼法与官网来源一致, 先按 CDX 列出作品页网址 HTTP 200 的快照, 从新到旧逐份试到认得出本片为止 (下架后的 404 页返回 200,
会盖住以前的好页; 每部 1 次查询 (MARRION 一个系列目录一次) + 最多 ``MAX_SNAPSHOT_TRIES`` 次取页). 按下面的次序认番号:

- Will / Outvision 集团官网 (``official`` 的番号前缀与片商别名映射): ``https://<域名>/works/detail/<番号小写无横线>``,
  页面结构与官网一致, 解析直接复用 ``OfficialCrawler.parse_detail_page``.
- KMP (km-produce.com, 站方目前打不开): ``https://www.km-produce.com/works/<前缀小写>-<数字>``, 前缀表见
  ``kmp_prefix_data``. 字段: 标题 / 简介 / 出演女优 / 監督 / レーベル / ジャンル / 発売日 / 収録時間 / 封套.
- MARRION (marrion-av.com, 我们的网络连不上): 网址里带系列目录, 且同一部在存档里有 ``…/`` 与 ``…/index.html`` 等写法,
  所以按目录逐个做 CDX 前缀查询, 查到快照就停. 目录表见 ``marrion_site_data``, 解析见 ``marrion_pages``.
- unfinished (unfinished-av.com, 同样连不上): 精确网址查询, 前缀表同在 ``marrion_site_data``.

MARRION / unfinished 的封面原站取不到, 换成这份快照时间的存档地址; 不给剧照.
页面品番必须与查询番号一致, 否则视为没有 (存档的 200 也可能是软 404 或别的页面).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, override
from urllib.parse import urljoin

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..archive import (
    SNAPSHOT_ROOT,
    Snapshot,
    attach_snapshot,
    fetch_snapshot_html,
    find_snapshots_cdx,
    find_snapshots_cdx_prefix,
)
from ..base import Crawler, CrawlerProfile
from ..kmp_prefix_data import KMP_PREFIXES
from ..marrion_site_data import UNFINISHED_PREFIXES
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_routing import number_prefix
from ..parsing import extract_all_texts, extract_text
from ..work_number import canonical_number
from .marrion_pages import (
    is_marrion_page,
    is_unfinished_page,
    lists_number,
    marrion_urls,
    page_number,
    parse_marrion_page,
    parse_unfinished_page,
    unfinished_url,
)
from .official import OfficialCrawler
from .official_legacy import listed_numbers

if TYPE_CHECKING:
    from parsel import SelectorList

    from ...config import SiteConfig
    from ..http import HttpClient

KMP_ORIGIN = "https://www.km-produce.com"
KMP_MAKER = "ケイ・エム・プロデュース"
MAX_SNAPSHOT_TRIES = 4
"""(fork) 一部片最多取几份快照."""
_KMP_NUMBER = re.compile(r"^\d*([A-Za-z]+)[-_]?(\d+)$")
_KMP_COPYRIGHT_LINE = re.compile(r"^『制作・著作[^』]*』$")
_ORIGINAL_URL = re.compile(r"/web/(\d{14})id_/(.+)$")


def kmp_url(number: str) -> str | None:
    """番号 → KMP 作品页网址; 拆不出前缀与数字返回 ``None`` (前缀是否归 KMP 由调用方按前缀表判断)."""
    match = _KMP_NUMBER.match(number.strip())
    if match is None:
        return None
    digits = match.group(2).lstrip("0").rjust(3, "0")
    return f"{KMP_ORIGIN}/works/{match.group(1).lower()}-{digits}"


def _dd_links(dl: SelectorList[Selector], label: str) -> list[str]:
    """``<dt>标签</dt><dd>…<a>名</a>…</dd>`` 里的链接文字."""
    cells = dl.xpath(f'./dt[normalize-space()="{label}"]/following-sibling::dd[1]')
    return list(dict.fromkeys(item.strip() for item in cells.xpath(".//a/text()").getall() if item.strip()))


def _dd_text(dl: SelectorList[Selector], label: str) -> str:
    cells = dl.xpath(f'./dt[normalize-space()="{label}"]/following-sibling::dd[1]')
    return " ".join(part.strip() for part in cells.xpath(".//text()").getall() if part.strip())


def parse_kmp_page(text: str, url: str) -> MediaMetadata | None:
    """KMP 作品页 → 元数据; 解析不出标题或品番、品番与网址里的不符时返回 ``None``."""
    html = Selector(text=text)
    title = extract_text(html, '//div[@class="pagettl"]/h1/text()', "//article[@id='single']//h1/text()")
    details = html.xpath('//section[@id="details"]')
    number = _dd_text(details.xpath('.//dl[@class="second"]'), "品番")
    if not title or not number:
        return None
    expected = url.rstrip("/").rsplit("/", 1)[-1]
    if canonical_number(number) != canonical_number(expected):
        return None

    first = details.xpath('.//dl[@class="first"]')
    second = details.xpath('.//dl[@class="second"]')
    release = _dd_text(second, "発売日").replace("/", "-")
    runtime_match = re.search(r"(\d+)", _dd_text(second, "収録時間"))
    labels = _dd_links(first, "レーベル")

    intro = [line.strip() for line in "\n".join(details.xpath('.//p[@class="intro"]//text()').getall()).split("\n")]
    plot = "\n".join(line for line in intro if line and not _KMP_COPYRIGHT_LINE.match(line))
    cover = extract_text(html, '//p[@id="fulljk"]//a/@href', '//p[@id="fulljk"]//img/@src')
    cover_url = urljoin(url, cover) if cover else None

    return MediaMetadata(
        number=number.strip().upper(),
        title=title,
        actors=film_actors(
            extract_all_texts(html, '//section[@id="details"]//dl[@class="first"]/dd[@class="act"]//a/text()')
            or _dd_links(first, "出演女優")
        ),
        studio=KMP_MAKER,
        publisher=labels[0] if labels else None,
        release=release or None,
        release_physical=release or None,
        runtime=int(runtime_match.group(1)) if runtime_match else None,
        tags=_dd_links(first, "ジャンル"),
        plot=plot or None,
        directors=_dd_links(first, "監督"),
        thumb_urls=[cover_url] if cover_url else [],
        source_url=url,
    )


def _lists_number(text: str, url: str) -> bool:
    """(fork) 页面的「品番」处 (任何版式) 有网址这个番号."""
    if is_marrion_page(url) or is_unfinished_page(url):
        return lists_number(text, url)
    wanted = canonical_number(url.rstrip("/").rsplit("/", 1)[-1])
    return any(canonical_number(token) == wanted for token in listed_numbers(Selector(text=text)))


def _missing(detail: str) -> SourceError:
    """站内查无此片 (软 404 / 品番对不上): 引擎记成「没有」, 不记失败站."""
    return SourceError(FailureReason.NOT_FOUND, detail=detail)


class WaybackOfficialCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    def __init__(self, client: HttpClient, config: SiteConfig | None = None) -> None:
        super().__init__(client, config)
        # 番号 → 官网域名的映射与官网来源是同一份 (含前序聚合结果里的片商别名), 这里不另写一份.
        self._official = OfficialCrawler(client=self.client, config=self.config)
        self._candidates: dict[str, list[Snapshot]] = {}  # (fork) 首份快照地址 → _search 查到的快照

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WAYBACK_OFFICIAL,
            mirror_of=SiteName.OFFICIAL,
            base_url="https://web.archive.org",
            urls=["https://archive.org"],
            traits=frozenset({SourceTrait.RESCUE}),
            # 官网旧页 (Will 集团 / KMP / MARRION / unfinished) 解析得出的字段.
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.PLOT,
                    MetadataField.ACTORS,
                    MetadataField.DIRECTORS,
                    MetadataField.TAGS,
                    MetadataField.SERIES,
                    MetadataField.RELEASE,
                    MetadataField.RUNTIME,
                    MetadataField.PUBLISHER,
                    MetadataField.STUDIO,
                    MetadataField.THUMB_URLS,
                    # 官网页解析会给竖版封面与剧照 (KMP 页没有, 那时该字段为空, 不影响采用).
                    MetadataField.POSTER_URLS,
                    MetadataField.EXTRAFANART,
                }
            ),
        )

    def _original_url(self, query: SearchQuery) -> str | None:
        """官网作品页的原网址 (MARRION 有多个目录时是第一个); 不归任何一家为 ``None``."""
        urls = self._original_urls(query)
        return urls[0] if urls else None

    def _original_urls(self, query: SearchQuery) -> list[str]:
        """官网作品页的原网址: Will 集团的映射优先, 其次 KMP 前缀表、MARRION 目录表、unfinished 前缀表."""
        domain = self._official._resolve_domain(query, self.config)
        if domain:
            return [f"https://{domain}/works/detail/{query.number.upper().replace('-', '').lower()}"]
        if number_prefix(query.number) in KMP_PREFIXES or self._extra_prefix(query):
            url = kmp_url(query.number)
            return [url] if url else []
        if urls := marrion_urls(query.number):
            return urls
        if number_prefix(query.number) in UNFINISHED_PREFIXES and (url := unfinished_url(query.number)):
            return [url]
        return []

    def _extra_prefix(self, query: SearchQuery) -> bool:
        """站点设置的补充前缀并入 KMP 前缀 (与专属站前缀路由同一口径, 但只认字母前缀项)."""
        config = self.config
        if config is None:
            return False
        prefix = number_prefix(query.number)
        return bool(prefix) and any(item.strip().upper() == prefix for item in config.extra_number_prefixes)

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return self._original_url(query) is not None

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = self._original_urls(query)
        if not urls:
            return None
        if is_marrion_page(urls[0]):
            snapshots = await self._find_marrion(urls)
        else:
            # (fork) 不按长度筛: 旧版式的小页比现行的软 404 页还小, 只看内容认.
            snapshots = await find_snapshots_cdx(self.client, urls[0], min_length=0)
        if not snapshots:
            # 存档里没有快照 = 站内查无此片, 不是请求出错: 抛 NOT_FOUND, 引擎不把它记成失败站.
            raise SourceError(FailureReason.NOT_FOUND, detail="没有网页存档快照")
        self._candidates[snapshots[0].raw_url] = snapshots[:MAX_SNAPSHOT_TRIES]
        return snapshots[0].raw_url

    async def _find_marrion(self, urls: list[str]) -> list[Snapshot]:
        """(fork) 按系列目录逐个做前缀查询, 查到本片作品页的快照就停."""
        wanted = page_number(urls[0])
        for url in urls:
            # 前缀不带末尾斜杠: 存档的索引键没有它, 带上会漏掉 ``…/<番号>/`` 这种写法.
            snapshots = await find_snapshots_cdx_prefix(
                self.client, url.rstrip("/"), lambda original: page_number(original) == wanted
            )
            if snapshots:
                return snapshots
        return []

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        match = _ORIGINAL_URL.search(url)
        if match is None:
            raise _missing("不是存档地址")
        first = Snapshot(match.group(2), match.group(1))
        queue = self._candidates.pop(url, [first])  # (fork) 逐份试
        listed = False
        for snapshot in queue:
            text = await fetch_snapshot_html(self.client, snapshot)
            parsed = _parse_snapshot(text, snapshot.original_url)
            if parsed is not None:
                if is_marrion_page(snapshot.original_url) or is_unfinished_page(snapshot.original_url):
                    # (fork) 原站连不上, 封面走存档 (存档会自动转到时间最近的一份)
                    parsed.thumb_urls = [f"{SNAPSHOT_ROOT}/{snapshot.timestamp}id_/{u}" for u in parsed.thumb_urls]
                return attach_snapshot(parsed, snapshot)
            listed = listed or (
                not snapshot.original_url.startswith(KMP_ORIGIN) and _lists_number(text, snapshot.original_url)
            )
        if listed:  # (fork) 页面上有本片番号却解析不出: 记解析失败, 不记「站内没有」
            raise SourceError(FailureReason.PARSE_ERROR, detail="存档页有本片品番但解析不出")
        raise _missing("存档页不是该作品的详情页 (404 页、别的页面或品番与网址不符)")


def _parse_snapshot(text: str, original: str) -> MediaMetadata | None:
    """一份快照 → 元数据; 不是本片的详情页返回 ``None``."""
    if original.startswith(KMP_ORIGIN):
        return parse_kmp_page(text, original)
    if is_marrion_page(original):
        return parse_marrion_page(text, original)
    if is_unfinished_page(original):
        return parse_unfinished_page(text, original)
    parsed = OfficialCrawler.parse_detail_page(text, original)
    # 官网页面里的品番是首个必须对上的字段: 软 404 页没有品番 (解析为 ``None``), 别的作品页的品番与网址不符.
    if parsed is None or canonical_number(parsed.number) != canonical_number(original.rstrip("/").rsplit("/", 1)[-1]):
        return None
    return parsed
