"""网页存档里的 MGS 旧详情页 (兜底来源, 第三段; 只补片长).

Prestige 系 (ABP 等) 的片, DMM 只有 DVD 片长, 文件却常是 MGS 配信版 (带「MGS だけの特典映像」, 比 DVD 长); MGS 下架后站内搜不到, 目录
(``product_detail_sitemap*.xml.gz``) 里也没有, 网页存档里却留着当年的详情页 (「収録時間」写的是配信版片长).

只在引擎判定「片长对不上文件、番号属于 MGS 厂牌前缀 (``MGSTAGE_PREFIXES``)、mgstage 没有结果」时才请求 (``aggregate/engine.py``
的 ``RescueTrigger.RUNTIME_UNMATCHED``); 每部 1 次 CDX 查询 + 1 次取页. 网址是 ``product_detail/<番号>/``; 页面解析复用 ``mgstage.parse_detail_page``.
存档里很多条是年龄确认页 (2.4 KB 上下) 或 302: CDX 只取 HTTP 200 且长度够大的, 取回的页面没有标题 / 品番对不上也按「没有内容」(``NOT_FOUND``) 处理,
不是请求失败, 也不会把空值写进快照.
"""

from __future__ import annotations

import re
from typing import override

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


class WaybackMgstageCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对; 只允许补片长."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WAYBACK_MGSTAGE,
            base_url="https://web.archive.org",
            urls=["https://archive.org"],
            traits=frozenset({SourceTrait.RESCUE}),
            # 页面上其它字段 (标题 / 演员 / 日期) 照样解析进快照供身份核对, 但不拿来补空字段: MGS 配信版的标题带特典标记, 与 DMM 不同口径.
            rescue_fields=frozenset({MetadataField.RUNTIME}),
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
        return snapshots[0].raw_url

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        match = _ORIGINAL_URL.search(url)
        if match is None:
            raise _missing("不是存档地址")
        snapshot = Snapshot(match.group(2), match.group(1))
        text = await fetch_snapshot_html(self.client, snapshot)
        parsed = parse_detail_page(text, snapshot.original_url)
        if parsed is None:
            raise _missing("存档页没有内容 (年龄确认页或下架后的跳转页)")
        listed = extract_text(Selector(text=text), '//th[contains(text(),"品番")]/following-sibling::td/text()')
        if canonical_number(listed) != canonical_number(snapshot.original_url.rstrip("/").rsplit("/", 1)[-1]):
            raise _missing("存档页品番与网址不符")
        parsed.external_id = None
        return attach_snapshot(parsed, snapshot)
