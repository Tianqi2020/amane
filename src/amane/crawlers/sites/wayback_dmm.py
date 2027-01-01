"""网页存档里的 DMM 旧详情页 (兜底来源, 第三段).

DMM 下架的片, 现行站点搜不到; 网页存档 (web.archive.org) 里常还留着 2005-2020 年间的旧版详情页.
旧页是服务端渲染的表格 (``<td class="nw">标签：</td><td>值</td>``), 与现行页面 (``dt`` / ``dd`` 与 GraphQL) 结构不同,
所以单独解析. 定位只靠 cid 拼出来的精确网址: 先查配信页, 没有快照、或快照都不是本片详情页 (年龄确认页等) 再查通販 DVD 页.
每个网址按 CDX 列出快照, 从新到旧逐份试 (每部最多 2 次查询 + ``2 * MAX_SNAPSHOT_TRIES`` 次取页).
cid 优先取 r18 镜像里这个番号的配信 / 通販行 (带店铺前缀的 ``55t2800530``、``24qbd00076`` 从番号推不出来), 镜像没有才按番号推导;
页面上的品番必须与网址里的 cid 一致, 否则视为没有 (存档的 200 也可能是年龄确认页或另一部片).

字段: 标题 / 简介 / 配信開始日 (``release_digital``) / 発売日 (``release_physical``) / 収録時間 / 出演者 / 監督 /
シリーズ / メーカー / レーベル / ジャンル / 封面 / 剧照. 剧照与封面指向 ``pics.dmm.co.jp``, 可能已撤: 地址照旧交给图片下载,
撤掉的会被占位图识别过滤. 不取评分 (旧页只有星图).
"""

from __future__ import annotations

import re
from contextvars import ContextVar  # (fork)
from typing import TYPE_CHECKING, override

from parsel import Selector

from ... import task_issues  # (fork)
from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from .. import partial
from ..archive import Snapshot, attach_snapshot, fetch_snapshot_html, find_snapshots_cdx
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text
from ..r18dev.database import report_read_failure  # (fork)
from ..r18dev.repository import R18Repository
from ..work_number import canonical_number
from .dmm import DmmCrawler, _extrafanart_urls
from .dmm_cdn import cid_from_detail_url, cid_image_candidates, image_candidates, poster_candidates

if TYPE_CHECKING:
    from parsel import SelectorList

    from ...config import SiteConfig
    from ..http import HttpClient
    from ..r18dev import R18Database

MAX_SNAPSHOT_TRIES = 3
"""(fork) 一个网址最多取几份快照."""
_MIRROR_ERROR: ContextVar[SourceError | None] = ContextVar("amane_wayback_dmm_mirror_error", default=None)
"""(fork) 本次检索里 r18 镜像查商品编号没查成的原因."""
_MIN_LENGTH = 5000
"""(fork) CDX 记录长度下限: 年龄确认页约 4k, 详情页压缩后在 1 万以上."""
#: 站内「无」的占位写法.
_EMPTY_VALUES = frozenset({"", "-", "--", "---", "----"})
_LABEL_TAIL = re.compile(r"[：:\s]+$")
_CID_IN_URL = re.compile(r"cid=([^/&?]+)")
_OLD_TITLE = re.compile(r"DMM\s*アダルト\s*:\s*\[(.+)\]")
_PLOT_TEXT = (
    '(//div[contains(@class,"mg-b20") and contains(@class,"lh4")])[1]'
    '//text()[not(ancestor::p[contains(@class,"tx10")]) and not(ancestor::script) and not(ancestor::style)'
    # (fork) 通販页套在同一块里的不是简介: 便利店取货说明, 特典・套装信息框, 正文后面的写真集等购买链接.
    ' and not(ancestor::div[contains(@class,"tx12")]) and not(ancestor::div[contains(@class,"d-boxother")])'
    ' and not(ancestor::a[contains(@href,"/mono/book/")])]'
)
_OLD_PLOT_TEXT = (
    '(//td[contains(concat(" ", normalize-space(@class), " "), " text ") and @colspan="3"])[1]'
    "//text()[not(ancestor::script) and not(ancestor::style)]"
)


def _row_values(html: Selector) -> dict[str, SelectorList[Selector]]:
    """详情表的 标签 → 值单元格; 同名标签取第一个. 标签格是 ``class=nw`` (侧栏里没有), 2005–2006 年的通販页没有这个类,
    标签格是 ``noWrap`` 且文字以「：」结尾 (侧栏与价格格不以它结尾)."""
    rows: dict[str, SelectorList[Selector]] = {}
    for label_cell in html.xpath('//td[contains(concat(" ", normalize-space(@class), " "), " nw ") or @nowrap]'):
        raw = "".join(label_cell.xpath(".//text()").getall()).strip()
        if "nw" not in label_cell.attrib.get("class", "").split() and not raw.endswith(("：", ":")):
            continue
        label = _LABEL_TAIL.sub("", raw)
        value = label_cell.xpath("following-sibling::td[1]")
        if label and value and label not in rows:
            rows[label] = value
    return rows


def _old_page_title(html: Selector, actors: list[str]) -> str:
    """2005–2006 年的通販页没有 ``h1``, 作品名在 ``<title>DMM アダルト : [作品名] DVD</title>`` 的方括号里, 末尾空格后跟着出演者名 (去掉)."""
    found = _OLD_TITLE.search(extract_text(html, "//title/text()") or "")
    if found is None:
        return ""
    title = found.group(1).strip()
    for name in actors:
        if title.endswith(name) and title[: -len(name)].endswith((" ", "\u3000")):
            title = title[: -len(name)].rstrip(" \u3000")
    return title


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

    title = extract_text(html, '//h1[@id="title"]/text()', "//h1/text()") or _old_page_title(
        html, _links(rows.get("出演者"))
    )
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

    # 简介: 标题表后面第一个 ``div.mg-b20.lh4`` 里的文字; 其中的 ``p.tx10`` (配信方式免责声明)、``div.tx12`` (取货说明)、
    # ``div.d-boxother`` (特典信息框) 与指向 ``/mono/book/`` 的购买链接不是简介.
    # 配信页的简介是 div 的直属文本, 通販 DVD 旧页 (2011 年前后) 包在没闭合的 ``<p class="mg-b20">`` 里, 所以取后代文本;
    # 更早的通販页 (2005–2006 年, 没有这个 div) 简介在跨三列的 ``td.text`` 里.
    plot = "\n".join(extract_all_texts(html, _PLOT_TEXT) or extract_all_texts(html, _OLD_PLOT_TEXT))

    cover = extract_text(html, '//a[@name="package-image"]/@href', '//meta[@property="og:image"]/@content') or next(
        # 2005–2006 年的通販页只有本作的竖版小图 (``<cid>ps.jpg``), 没有封面链接; 侧栏的别片小图 cid 不同, 不取.
        (src for src in html.xpath("//img/@src").getall() if src.endswith(f"/{page_cid}/{page_cid}ps.jpg")),
        "",
    )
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

    def __init__(self, client: HttpClient, config: SiteConfig | None = None, *, r18_db: R18Database | None = None):
        super().__init__(client, config)
        # 只读 r18 镜像: 取番号对应的真实 cid; 未配置时只按番号推导.
        self._r18_db = r18_db
        # (fork) _search 返回的地址 → (该网址的快照, 还没查的网址)
        self._candidates: dict[str, tuple[list[Snapshot], list[str]]] = {}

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
        _MIRROR_ERROR.set(None)  # (fork)
        urls = await self._archive_urls(query.number)
        for index, url in enumerate(urls):
            snapshots = await self._snapshots(url)
            if snapshots:
                raw_url = snapshots[0].raw_url
                self._candidates[raw_url] = (snapshots, urls[index + 1 :])
                return raw_url
        if (error := _MIRROR_ERROR.get()) is not None:
            raise error  # (fork) 只按推导的网址查过: 是没取到, 不是「没有」
        # 存档里没有快照 = 站内查无此片, 不是请求出错: 抛 NOT_FOUND, 引擎不把它记成失败站.
        raise SourceError(FailureReason.NOT_FOUND, detail="没有网页存档快照")

    @override
    def _matches_number(self, result: MediaMetadata, query: SearchQuery) -> bool:
        """(fork) 这里不按番号串丢弃: 解析时页面品番已与网址 cid 核对, 店铺前缀 cid 拆出的写法与查询番号不同."""
        return True

    @override
    async def _fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        result = await super()._fetch(query, options)
        if result is None or canonical_number(result.number) == canonical_number(query.number):
            return result
        # 带店铺前缀的 cid (55t2800530) 拆不回番号: 网址 cid 是镜像里这个番号的行时, 按镜像的对应关系记成查询番号.
        found = _CID_IN_URL.search(result.source_url or "")
        if found is not None and found.group(1).lower() in await self._mirror_cids(query.number):
            return result.model_copy(update={"number": query.number})
        return result

    async def _snapshots(self, url: str) -> list[Snapshot]:
        return (await find_snapshots_cdx(self.client, url, min_length=_MIN_LENGTH))[:MAX_SNAPSHOT_TRIES]

    async def _archive_urls(self, number: str) -> list[str]:
        """配信页、通販页各一个: 镜像里有该类行就用最早那行的 cid, 没有才用 ``DmmCrawler.archive_urls`` 推导的."""
        guessed = DmmCrawler.archive_urls(number)
        if not guessed:
            return []
        try:
            rows = await self._mirror_rows(number)
        except SourceError as exc:  # (fork) 先按推导的网址查; 都没有快照时 ``_search`` 报这个错
            _MIRROR_ERROR.set(exc)
            rows = []
        digital = next((str(r["content_id"]) for r in rows if r.get("service_code") == "digital"), None)
        mono = next((str(r["content_id"]) for r in rows if r.get("service_code") == "mono"), None)
        urls = [
            f"https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={digital}/" if digital else guessed[0],
            f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={mono}/" if mono else guessed[1],
        ]
        return list(dict.fromkeys(urls))

    async def _mirror_cids(self, number: str) -> set[str]:
        return {str(r["content_id"]).lower() for r in await self._mirror_rows(number) if r.get("content_id")}

    async def _mirror_rows(self, number: str) -> list[dict]:
        """r18 镜像里这个番号的行 (最早发行的在前); 镜像未配置返回空列表. (fork) 查询失败抛 ``SourceError``, 和「镜像里没有」分开."""
        if self._r18_db is None:
            return []
        try:
            async with self._r18_db.session() as session:
                return [r for r in await R18Repository(session).find_video_rows(number) if r.get("content_id")]
        except Exception as exc:
            self.logger.warning("r18 cid lookup failed", number=number, error=str(exc))
            raise report_read_failure("从 r18 查网页存档要查的商品编号", number, exc) from exc  # (fork)

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        # ``url`` 是 ``.../web/<ts>id_/<原网址>``; 解析按原网址里的 cid 核对页面品番.
        original = url.split("id_/", 1)[-1]
        timestamp = re.search(r"/web/(\d{14})id_/", url)
        if timestamp is None:
            raise SourceError(FailureReason.NOT_FOUND, detail="不是存档地址")
        first = Snapshot(original, timestamp.group(1))
        queue, urls = self._candidates.pop(url, ([first], []))  # (fork) 逐份试, 配信页都无效再试通販页
        while True:
            for snapshot in queue:
                text = await fetch_snapshot_html(self.client, snapshot)
                parsed = parse_archived_dmm(text, snapshot.original_url)
                if parsed is not None:
                    return attach_snapshot(parsed, snapshot)
            if not urls:
                # 快照取到了却不是这部片的详情页 (年龄确认页 / 品番对不上): 站内查无此片, 不是请求出错.
                raise SourceError(FailureReason.NOT_FOUND, detail="存档页不是该作品的详情页")
            queue, urls = await self._snapshots(urls[0]), urls[1:]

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
        except Exception as error:
            if partial.is_absent(error):
                return False
            task_issues.warn("核对存档图片", url, error)
            raise  # (fork) 没问到不等于图不在: 交调用方, 这次不记探测结果
        return resp.status_code == 200
