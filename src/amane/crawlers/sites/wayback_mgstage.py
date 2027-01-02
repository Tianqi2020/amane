"""网页存档里的 MGS 旧详情页 (兜底来源, 第三段; 补片长, 别站都没简介时补简介).

Prestige 系 (ABP 等) 的片, DMM 只有 DVD 片长, 文件却常是 MGS 配信版 (带「MGS だけの特典映像」, 比 DVD 长); MGS 下架后站内搜不到, 目录
(``product_detail_sitemap*.xml.gz``) 里也没有, 网页存档里却留着当年的详情页 (「収録時間」写的是配信版片长).

只在引擎判定「片长对不上文件、番号属于 MGS 厂牌前缀 (``MGSTAGE_PREFIXES``)、mgstage 没有结果」时才请求 (``aggregate/engine.py``
的 ``RescueTrigger.RUNTIME_UNMATCHED``); 每部 1 次 CDX 查询 + 1 次取页. 网址是 ``product_detail/<番号>/``; 页面解析复用 ``mgstage.parse_detail_page``.
存档里很多条是年龄确认页 (2.4 KB 上下) 或 302: CDX 只取 HTTP 200 且长度够大的, 取回的页面没有标题 / 品番对不上也按「没有内容」(``NOT_FOUND``) 处理,
不是请求失败, 也不会把空值写进快照.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, override

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..archive import Snapshot, attach_snapshot, fetch_snapshot_html, find_snapshots_cdx
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery
from ..number_routing import is_mgs_number
from ..parsing import extract_text
from ..work_number import canonical_number
from .mgstage import parse_detail_page

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient

MGS_ORIGIN = "https://www.mgstage.com"
_ORIGINAL_URL = re.compile(r"/web/(\d{14})id_/(.+)$")


def mgs_detail_url(number: str) -> str | None:
    """番号 → MGS 详情页网址; 番号的厂牌前缀不归 MGS (``MGSTAGE_PREFIXES``) 返回 ``None``. 带数字段的站内番号 (``107STKO-005``) 无法由入参推出, 不处理."""
    cleaned = number.strip().upper()
    if not is_mgs_number(cleaned) or "-" not in cleaned:
        return None
    return f"{MGS_ORIGIN}/product/product_detail/{cleaned}/"


def _missing(detail: str) -> SourceError:
    # 存档里没有内容 = 站内查无此片, 不是请求出错: 引擎不把它记成失败站.
    return SourceError(FailureReason.NOT_FOUND, detail=detail)


MAX_SNAPSHOT_TRIES = 3
"""最多试几份合格快照 (新的在前): 最新一份解析不出时 (半截页 / 站点改版) 往前再试, 每次取页都走存档门限速."""


class WaybackMgstageCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对; 只补片长与简介."""

    def __init__(self, client: HttpClient, config: SiteConfig | None = None) -> None:
        super().__init__(client, config)
        #: 详情页网址 -> 搜索阶段列出的合格快照 (新的在前); 取页阶段取走.
        self._candidates: dict[str, list[Snapshot]] = {}

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WAYBACK_MGSTAGE,
            mirror_of=SiteName.MGSTAGE,
            base_url="https://web.archive.org",
            urls=["https://archive.org"],
            traits=frozenset({SourceTrait.RESCUE}),
            # 页面上其它字段 (标题 / 演员 / 日期) 照样解析进快照供身份核对, 但不拿来补空字段: MGS 配信版的标题带特典标记, 与 DMM 不同口径.
            # (fork) 简介例外: 别的站都没有简介时补它 (与文件对应的 MGS 配信版商品页, 比旧 NFO 里存的可靠), 见 ``aggregate/engine._guarded_rescue``.
            rescue_fields=frozenset({MetadataField.RUNTIME, MetadataField.PLOT}),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return mgs_detail_url(query.number) is not None

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        url = mgs_detail_url(query.number)
        if url is None:
            return None
        snapshots = await find_snapshots_cdx(self.client, url)
        if not snapshots:
            raise _missing("没有可用的网页存档快照 (只有年龄确认页 / 跳转)")
        self._candidates[url] = snapshots[:MAX_SNAPSHOT_TRIES]
        return snapshots[0].raw_url

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        match = _ORIGINAL_URL.search(url)
        if match is None:
            raise _missing("不是存档地址")
        first = Snapshot(match.group(2), match.group(1))
        queue = self._candidates.pop(first.original_url, [first])
        if first not in queue:
            queue = [first]
        for snapshot in queue:
            text = await fetch_snapshot_html(self.client, snapshot)
            parsed = parse_detail_page(text, snapshot.original_url)
            if parsed is None:
                continue  # 年龄确认页 / 半截页: 试下一份
            listed = extract_text(
                Selector(text=text), 'normalize-space(//th[contains(text(),"品番")]/following-sibling::td[1])'
            )
            if canonical_number(listed) != canonical_number(snapshot.original_url.rstrip("/").rsplit("/", 1)[-1]):
                continue
            parsed.external_id = None
            return attach_snapshot(parsed, snapshot)
        raise _missing("存档页没有内容 (年龄确认页、半截页或品番与网址不符)")
