"""网页存档里的 DMM 旧详情页 (兜底来源, 第三段).

DMM 下架的片, 现行站点搜不到; 网页存档 (web.archive.org) 里常还留着 2017-2020 年间的旧版详情页.
旧页是服务端渲染的表格 (``<td class="nw">标签：</td><td>值</td>``), 与现行页面 (``dt`` / ``dd`` 与 GraphQL) 结构不同,
所以单独解析. 定位只靠 cid 拼出来的精确网址: 先查配信页, 没有快照再查通販 DVD 页 (每部最多 2 次可用性查询 + 1 次取页);
页面上的品番必须与查询番号一致, 否则视为没有 (存档的 200 也可能是年龄确认页或另一部片).

字段: 标题 / 简介 / 配信開始日 (``release_digital``) / 発売日 (``release_physical``) / 収録時間 / 出演者 / 監督 /
シリーズ / メーカー / レーベル / ジャンル / 封面 / 剧照. 剧照与封面指向 ``pics.dmm.co.jp``, 可能已撤: 地址照旧交给图片下载,
撤掉的会被占位图识别过滤. 不取评分 (旧页只有星图).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, override

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..archive import Snapshot, attach_snapshot, fetch_snapshot_html, find_snapshot
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text
from ..work_number import canonical_number
from .dmm import DmmCrawler, _extrafanart_urls
from .dmm_cdn import cid_from_detail_url, cid_image_candidates, image_candidates, poster_candidates

if TYPE_CHECKING:
    from parsel import SelectorList

#: 站内「无」的占位写法.
_EMPTY_VALUES = frozenset({"", "-", "--", "---", "----"})
_LABEL_TAIL = re.compile(r"[：:\s]+$")
_CID_IN_URL = re.compile(r"cid=([^/&?]+)")


def _row_values(html: Selector) -> dict[str, SelectorList[Selector]]:
    """详情表的 标签 → 值单元格; 同名标签取第一个 (侧栏里没有 ``class=nw`` 的单元格)."""
    rows: dict[str, SelectorList[Selector]] = {}
    for label_cell in html.xpath('//td[contains(concat(" ", normalize-space(@class), " "), " nw ")]'):
        label = _LABEL_TAIL.sub("", "".join(label_cell.xpath(".//text()").getall()).strip())
        value = label_cell.xpath("following-sibling::td[1]")
        if label and value and label not in rows:
            rows[label] = value
    return rows


def _text(cell: SelectorList[Selector] | None) -> str:
    if not cell:
        return ""
    text = " ".join(part.strip() for part in cell.xpath(".//text()").getall() if part.strip())
    return "" if text in _EMPTY_VALUES else text


def _links(cell: SelectorList[Selector] | None) -> list[str]:
    if not cell:
        return []
    return list(dict.fromkeys(item.strip() for item in cell.xpath(".//a/text()").getall() if item.strip()))


def parse_archived_dmm(text: str, url: str) -> MediaMetadata | None:
    """旧版 DMM 详情页 → 元数据. ``url`` 是存档里的原网址 (含 cid); 页面品番与它不符、或解析不出标题时返回 ``None``."""
    html = Selector(text=text)
    rows = _row_values(html)

    title = extract_text(html, '//h1[@id="title"]/text()', "//h1/text()")
    page_cid = _text(rows.get("品番")).lower()
    expected = _CID_IN_URL.search(url)
    if not title or not page_cid or expected is None:
        return None
    if canonical_number(page_cid) != canonical_number(expected.group(1)):
        return None

    digital = DmmCrawler._parse_release(_text(rows.get("配信開始日")))
    physical = DmmCrawler._parse_release(_text(rows.get("商品発売日") or rows.get("発売日")))
    runtime = DmmCrawler._parse_runtime(_text(rows.get("収録時間")))
    actors = _links(rows.get("出演者"))
    directors = _links(rows.get("監督"))
    series = _links(rows.get("シリーズ"))
    studio = _links(rows.get("メーカー"))
    publisher = _links(rows.get("レーベル"))
    tags = _links(rows.get("ジャンル"))

    # 简介: 标题表后面的 ``div.mg-b20.lh4`` 里的文本节点; 其中的 ``p.tx10`` 是配信方式的免责声明, 不是简介.
    plot = "\n".join(extract_all_texts(html, '//div[contains(@class,"mg-b20") and contains(@class,"lh4")][1]/text()'))

    cover = extract_text(html, '//a[@name="package-image"]/@href', '//meta[@property="og:image"]/@content')
    cover = cover.replace("ps.jpg", "pl.jpg")
    thumb_urls = image_candidates(cover) if cover else []

    return MediaMetadata(
        number=canonical_number(page_cid),
        title=title,
        actors=film_actors(actors),
        studio=studio[0] if studio else None,
        publisher=publisher[0] if publisher else None,
        release=physical or digital,
        release_physical=physical,
        release_digital=digital,
        runtime=runtime,
        tags=tags,
        series=series[0] if series else None,
        plot=plot or None,
        thumb_urls=thumb_urls,
        poster_urls=poster_candidates(cover) if cover else [],
        directors=directors,
        extrafanart=_extrafanart_urls(html),
        source_url=url,
    )


class WaybackDmmCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WAYBACK_DMM,
            base_url="https://web.archive.org",
            urls=["https://archive.org"],
            traits=frozenset({SourceTrait.RESCUE}),
            # 存档里的旧详情页解析得出的字段 (没有预告片 / 评分).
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
                    MetadataField.POSTER_URLS,
                    MetadataField.THUMB_URLS,
                    MetadataField.EXTRAFANART,
                }
            ),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        """只有有码 (或未分类) 且番号拆得出字母与数字的才查; 其余不发任何请求."""
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return bool(DmmCrawler.archive_urls(query.number))

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        """依次查配信页、通販页有没有快照; 返回第一份快照的原始页地址."""
        for url in DmmCrawler.archive_urls(query.number):
            snapshot = await find_snapshot(self.client, url)
            if snapshot is not None:
                return snapshot.raw_url
        # 存档里没有快照 = 站内查无此片, 不是请求出错: 抛 NOT_FOUND, 引擎不把它记成失败站.
        raise SourceError(FailureReason.NOT_FOUND, detail="没有网页存档快照")

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        # ``url`` 是 ``.../web/<ts>id_/<原网址>``; 解析按原网址里的 cid 核对页面品番.
        original = url.split("id_/", 1)[-1]
        timestamp = re.search(r"/web/(\d{14})id_/", url)
        if timestamp is None:
            raise SourceError(FailureReason.NOT_FOUND, detail="不是存档地址")
        snapshot = Snapshot(original, timestamp.group(1))
        text = await fetch_snapshot_html(self.client, snapshot)
        parsed = parse_archived_dmm(text, original)
        if parsed is None:
            # 快照取到了却不是这部片的详情页 (年龄确认页 / 品番对不上): 站内查无此片, 不是请求出错.
            raise SourceError(FailureReason.NOT_FOUND, detail="存档页不是该作品的详情页")
        return attach_snapshot(parsed, snapshot)

    async def probe_cdn_images(self, meta: MediaMetadata) -> tuple[list[str], list[str]]:
        """(第三段采用之后) DMM 详情页已 404 / 存档页没带封面时, 按存档原页网址里的 cid 拼图床地址并探测是否还在: 返回 (封面候选, 海报候选).

        调用方只在这个结果已通过身份核对时才调用 (cid 来自核对过的存档页, 不是凭番号猜的). 每个候选 (高清与标准地址) 逐个探测, 只留还在的; 探测用 HEAD 且不跟随跳转 (pics 缺图是 302 到占位图, aws 缺图是 404), 状态 200 才算存在.
        """
        parsed = cid_from_detail_url(meta.source_url)
        if parsed is None:
            return [], []
        thumbs, posters = cid_image_candidates(*parsed)
        alive_thumbs = [url for url in thumbs if await self._image_alive(url)]
        alive_posters = [url for url in posters if await self._image_alive(url)]
        return alive_thumbs, alive_posters

    async def _image_alive(self, url: str) -> bool:
        try:
            resp = await self.client.request("HEAD", url, allow_redirects=False, max_attempts=1)
        except Exception:
            return False
        return resp.status_code == 200
