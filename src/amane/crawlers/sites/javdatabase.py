"""JAV Database (javdatabase.com) 作品页: 兜底来源 (第三段), 主要给 DMM 已下架的片补封面与发售日.

站点直连可达 (WordPress + LiteSpeed, Cloudflare 缓存, 无挑战页), 不需要 cookie. 作品页网址就是番号: ``/movies/<番号小写带横杠>/``
(例 ``/movies/rctd-072/``), 没有该番号返回 404 (页面标题「Page Not Found」). 站内检索 ``/?s=`` 对无短横线写法 (``rctd072``) 不命中,
因此一律由番号拆成「字母 + 数字」拼出地址, 不使用检索. 页面没有 JSON-LD, 结构是 ``<p class="mb-1"><b>标签: </b>值</p>``:
``DVD ID`` / ``Content ID`` (DMM cid) / ``Release Date`` / ``Runtime`` / ``Studio`` / ``Director`` / ``JAV Series`` / ``Idol(s)/Actress(es)``.

站点全部文字是英文 (标题是机翻、人名是罗马字且西洋姓名序, 偶有被括号拆坏的名字), 没有日文. 因此:

- 不产出 ``actors``: 罗马字名单与参照里的日文名单必然 "完全不相交", 会被兜底身份核对当成演员冲突而丢掉本来对的页面.
- ``rescue_fields`` 只声明 发售日 / 片长 / 封面; 标题与片商是英文, 不拿来补日文库的空字段 (原样留在快照里).

封面: ``/covers/full/<目录>/<cid>pl.webp`` (DMM pl 图的站内镜像, 竖版小图是 ``/covers/thumb/<目录>/<cid>ps.webp``, 147x200).
站内图在 DMM 下架后仍在; 站点没有该片封面时的地址不实测, 这里只排除明显的占位文件名.

误命中: 同一个番号在站内可能是另一部旧片 (实测 MIDV-023 页面是 2010 年 Graffiti Japan 的同号旧片, DMM cid ``48midv00023``,
而现行 MIDV-023 是另一部). 防线两层: 本来源在有参照发售日 (``query.partial_result`` 的 release / release_physical / release_digital)
时, 页面发售日与所有参照日期都相差超过 ``DATE_TOLERANCE_DAYS`` 就拒收; 没有参照日期时页面无从自证, 只能放过, 由引擎的兜底身份核对
(``aggregate.rescue.judge_rescue``, 至少两个维度与参照一致) 决定是否采用.
"""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, override

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.connectivity import ConnectivityOutcome
from ...net.errors import FailureReason, RequestError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ...utils.dates import normalize_calendar_date
from ..base import Crawler, CrawlerProfile
from ..host_gate import paced, site_interval
from ..http import capture_detail
from ..models import FetchOptions, MediaMetadata, SearchQuery
from ..parsing import is_same_number

if TYPE_CHECKING:
    from ...aggregate.models import AggregatedMetadata

HOST = "www.javdatabase.com"
MIN_INTERVAL = 5.0
"""同一主机相邻请求的最小间隔 (秒)."""
DATE_TOLERANCE_DAYS = 366
"""页面发售日与参照发售日 (任一) 相差不超过这么多天才算同一部; 配信 / 实体版 / 站点录入口径的差异远小于它, 同号另一部旧片则差好几年."""

_NUMBER_SPLIT = re.compile(r"^(\d*[a-z]+)[-_ ]?(\d+)$")
_TITLE_PREFIX = re.compile(r"^\s*[A-Za-z0-9]+-\d+\s+-\s+")
_RUNTIME = re.compile(r"\d+")
_PLACEHOLDER = re.compile(r"now_printing|noimage|no-image|unknown|placeholder", re.IGNORECASE)


def page_url(base_url: str, number: str) -> str | None:
    """番号 → 作品页网址 (``/movies/rctd-072/``); 拆不出「字母 + 数字」两部分返回 ``None``."""
    match = _NUMBER_SPLIT.match(number.strip().lower())
    if match is None:
        return None
    return f"{base_url}/movies/{match.group(1)}-{match.group(2)}/"


def _value(html: Selector, label: str) -> Selector | None:
    """``<p class="mb-1"><b>label: </b>值</p>`` 的整个 ``p``."""
    rows = html.xpath(f'//p[contains(@class,"mb-1")][b[starts-with(normalize-space(), "{label}")]]')
    return rows[0] if rows else None


def _text(html: Selector, label: str) -> str:
    row = _value(html, label)
    if row is None:
        return ""
    return " ".join(part.strip() for part in row.xpath("./text()").getall() if part.strip())


def _tags(html: Selector, label: str) -> list[str]:
    row = _value(html, label)
    if row is None:
        return []
    return [name.strip() for name in row.xpath(".//a/text()").getall() if name.strip()]


def parse_movie_page(text: str, url: str) -> MediaMetadata | None:
    """作品页 → 元数据; 不是作品页 (没有 ``DVD ID`` 行) 返回 ``None``. 页面品番与查询番号是否相符由调用方核对."""
    html = Selector(text=text)
    number = _text(html, "DVD ID")
    if not number:
        return None
    title = _text(html, "Title") or _TITLE_PREFIX.sub("", " ".join(html.xpath("//h1//text()").getall()).strip())
    release = normalize_calendar_date(_text(html, "Release Date"))
    runtime_match = _RUNTIME.search(_text(html, "Runtime"))
    cover = (html.xpath('//*[@id="poster-container"]//img/@src').get() or "").strip()
    thumb = (html.xpath('//*[@id="thumbnailContainer"]//img/@src').get() or "").strip()
    studios = _tags(html, "Studio")
    directors = _tags(html, "Director")
    series = _tags(html, "JAV Series")
    return MediaMetadata(
        number=number.strip().upper(),
        title=title.strip() or None,
        studio=studios[0] if studios else None,
        directors=directors,
        series=series[0] if series else None,
        release=release,
        runtime=int(runtime_match.group()) if runtime_match and int(runtime_match.group()) > 0 else None,
        thumb_urls=[cover] if cover and not _PLACEHOLDER.search(cover) else [],
        poster_urls=[thumb] if thumb and not _PLACEHOLDER.search(thumb) else [],
        external_id=_text(html, "Content ID") or None,
        source_url=url,
    )


def _as_date(value: str | None) -> date | None:
    normalized = normalize_calendar_date(value)
    if normalized is None:
        return None
    try:
        return date.fromisoformat(normalized)
    except ValueError:
        return None


def reference_dates(reference: AggregatedMetadata | None) -> list[date]:
    """前序聚合结果里的发售日 (总发售日 / 实体版 / 配信), 解析得出的全部."""
    if reference is None:
        return []
    values = (reference.release, reference.release_physical, reference.release_digital)
    return [d for value in values if (d := _as_date(value)) is not None]


def date_conflicts(page_release: str | None, references: list[date]) -> bool:
    """页面发售日与每个参照日期都相差超过容差为真; 任一侧没有日期不算冲突."""
    page = _as_date(page_release)
    if page is None or not references:
        return False
    return all(abs((page - ref).days) > DATE_TOLERANCE_DAYS for ref in references)


class JavDatabaseCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVDATABASE,
            base_url="https://www.javdatabase.com",
            traits=frozenset({SourceTrait.RESCUE}),
            # 站内标题 / 片商 / 人名都是英文 (机翻与罗马字), 不补日文库的空字段; 只补发售日 / 片长 / 封面.
            rescue_fields=frozenset(
                {
                    MetadataField.RELEASE,
                    MetadataField.RUNTIME,
                    MetadataField.POSTER_URLS,
                    MetadataField.THUMB_URLS,
                }
            ),
        )

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测 ``/movies/`` (作品页同一路径前缀的列表页), 而不是首页: 首页可由 Cloudflare 缓存应答, 反映不出作品页是否可达."""
        return await self.client.check(f"{self.base_url}/movies/", cookies=self.cookies, headers=self.headers)

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return page_url(self.base_url, query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            url = page_url(self.base_url, query.number)
            if url is None:
                return None
            return await self._load(url, query.number, reference_dates(query.partial_result))

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return page_url(self.base_url, query.number)

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._load(url, None, [])

    async def _load(self, url: str, number: str | None, references: list[date]) -> MediaMetadata | None:
        """取页并解析; 404 / 不是作品页 / 页面品番与查询番号不等 / 发售日与参照差太多都是「站内没有这部片」(``None``)."""
        try:
            text = await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.JAVDATABASE, MIN_INTERVAL),
                lambda: self.client.get_html(url, cookies=self.cookies),
            )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        parsed = parse_movie_page(text, url)
        if parsed is None:
            return None
        if number is not None and not is_same_number(parsed.number, number):
            return None
        if date_conflicts(parsed.release, references):
            self.logger.info("javdatabase rejected: release date far from reference", number=parsed.number)
            return None
        return parsed
