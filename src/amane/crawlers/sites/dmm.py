"""按 URL 分类路由到 digital / mono / rental / Fanza TV / DMM TV 解析器."""

import asyncio
import difflib
import json
import re
import time
import unicodedata
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urljoin

from parsel import Selector
from pydantic import ValidationError

from ...enums import ActorGender, SiteName
from ...net.errors import FailureReason, SourceError, parse_detail
from ...observability import current
from ...parsing.actor_name import drop_ui_labels
from ...utils.dates import normalize_calendar_date
from ..base import Crawler, CrawlerProfile
from ..editions import (
    SPECIAL_SUFFIXES,
    EditionBasis,
    EditionKind,
    EditionProduct,
    EditionRef,
    cid_suffix,
    classify,
    special_title,
)
from ..hint import actors_match, hint_conflict, hint_matches, year_gap
from ..http import RequestError, capture_detail
from ..models import (
    FetchOptions,
    FileDuration,
    MediaMetadata,
    SearchHint,
    SearchQuery,
    SeriesRef,
    SeriesWork,
    film_actors,
)
from ..parsing import CSSSelector, extract_all_texts, extract_text
from ..r18dev.edition_rows import to_product
from ..r18dev.repository import R18Repository, is_edition_of, split_cid
from .dmm_api import (
    SERIES_PAGE_SIZE,
    DigitalResponse,
    DmmTvResponse,
    FanzaTvResponse,
    SeriesOfContentResponse,
    SeriesWorksResponse,
    _DigitalSampleImage,
    digital_payload,
    dmm_tv_payload,
    fanza_tv_payload,
    series_of_content_payload,
    series_works_payload,
)
from .dmm_cdn import image_candidates, poster_candidates

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient
    from ..r18dev import R18Database

#: 同号有兄弟条目时, 为找到与 hint 吻合的页面最多抓取的候选页数.
_HINT_PROBE_LIMIT = 4

#: 各分类页面与接口给出的评分都是五分制.
_SCORE_MAX = 5.0


class Category(StrEnum):
    FANZA_TV = "fanza_tv"
    DMM_TV = "dmm_tv"
    DIGITAL = "digital"
    PRIME = "prime"
    MONTHLY = "monthly"
    MONO = "mono"
    RENTAL = "rental"
    OTHER = "other"


_CATEGORY_PRIORITY: dict[Category, int] = {
    Category.DIGITAL: 100,
    Category.FANZA_TV: 90,
    Category.DMM_TV: 80,
    Category.MONO: 60,
    Category.PRIME: 50,
    Category.MONTHLY: 40,
    Category.RENTAL: 30,
    Category.OTHER: 0,
}


def _cid_suffix(cid: str) -> str | None:
    """cid 的版本后缀 (``1sdde733v`` → ``v``, 普通版为空串); 拆不出时 None."""
    parts = split_cid(cid)
    return parts[3] if parts is not None else None


def _mono_url(cid: str) -> str:
    """通販 DVD 详情页地址."""
    return f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={cid}/"


def _edition_url(product: EditionProduct) -> str:
    """商品详情页地址: 配信走新版详情页 (GraphQL), 实体走通販页."""
    if product.service == "mono":
        return _mono_url(product.product_id)
    return f"https://video.dmm.co.jp/av/content/?id={product.product_id}"


def _strip_cid_prefix(content_id: str) -> str:
    """去掉内容标识前的站点前缀, 只留番号段.

    DMM 的内容标识不是整齐的 ``番号 + 零填充``: 数字版常带 ``1`` 前缀 (``1sgki00013``),
    有的带 ``118`` / ``13``, 月额与素人站带 ``h_086`` 一类. 不剥掉就和检索番号对不上,
    同番号的旁支 (``1sgki00013c``) 反而因为字典序更大被选中.

    只在前缀后面紧跟字母时剥离, 纯数字标识不受影响.
    """
    return re.sub(r"^(?:h_\d+|\d+)(?=[a-z])", "", content_id.lower())


def _parse_category(url: str) -> Category:
    if "tv.dmm.co.jp" in url:
        return Category.FANZA_TV
    if "tv.dmm.com" in url:
        return Category.DMM_TV
    if "/digital/" in url or "video.dmm.co.jp" in url:
        return Category.DIGITAL
    if "/prime/" in url:
        return Category.PRIME
    if "/monthly/" in url:
        return Category.MONTHLY
    if "/mono/" in url:
        return Category.MONO
    if "/rental/" in url:
        return Category.RENTAL
    return Category.OTHER


#: 与配信页同号时值得合并通販 (mono) 页的主来源分类; DMM TV 页没有番号, 不参与.
_MERGEABLE_PRIMARY = frozenset({Category.DIGITAL, Category.FANZA_TV, Category.PRIME, Category.MONTHLY})


#: 同号配信候选最多抓几个 (含排在最前的那个), 控制每次刮削多出的请求数.
_MAX_PRIMARY_CANDIDATES = 3
_DURATION_PROBE_LIMIT = 4

#: 文件片长与页面标称对不上时, 为找特典版 / 分割版商品最多多抓几页 (镜像给出的候选先抓, 没有镜像时按 ``v`` / ``ex`` / ``sp`` 推导).
_EDITION_PROBE_LIMIT = 3

_SPLIT_CID_SUFFIX = re.compile(r"cid=[^/&]*\d[a-z]/?")
"""cid 在数字后带字母后缀 (`1sgki00010c` 一类的分割版 / 特别版商品): 按文件时长挑商品时排在后面."""


_PERFORMER_URL_RE = re.compile(r"""url:\s*['"]([^'"]*/detail/performer/[^'"]*)['"]""")


def _performer_fragment_url(html: Selector, page_url: str, cid: str) -> str | None:
    """通販页演员栏只直接列 10 人, 后面跟「▼すべて表示する」(``a#a_performer``), 其余由页内脚本异步加载.

    有该按钮时返回完整演员片段的地址 (取页内脚本里的地址, 没有就按 cid 拼); 没有按钮返回 ``None``.
    """
    if not html.xpath("//a[@id='a_performer']"):
        return None
    match = _PERFORMER_URL_RE.search(" ".join(html.xpath("//script/text()").getall()))
    path = match.group(1) if match else (f"/mono/dvd/-/detail/performer/=/cid={cid}/" if cid else None)
    return urljoin(page_url, path) if path else None


def _performer_fragment_names(fragment: str) -> list[str]:
    """完整演员片段是一串 ``<a>``; 取全部链接文字并去掉按钮文字."""
    names = [
        text.strip()
        for text in Selector(text=fragment).xpath("//a[contains(@href, 'article=actress')]/text()").getall()
    ]
    return drop_ui_labels(_dedupe([name for name in names if name]))


def _norm_text(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _same_film(digital: MediaMetadata, mono: MediaMetadata) -> bool:
    """两页是同一部片: 标题相似度 >= 0.5, 或演员有交集; 片商相同只作辅助 (同时标题相似度 >= 0.3)."""
    a, b = _norm_text(digital.title), _norm_text(mono.title)
    ratio = difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    if ratio >= 0.5:
        return True
    if {_norm_text(x.name) for x in digital.actors} & {_norm_text(x.name) for x in mono.actors} - {""}:
        return True
    studio = _norm_text(digital.studio)
    return ratio >= 0.3 and bool(studio) and studio == _norm_text(mono.studio)


def _dedupe(urls: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(urls))


def merge_digital_mono(digital: MediaMetadata, mono: MediaMetadata) -> MediaMetadata:
    """同号配信页与通販页合并为一条.

    实体发售日取通販页, 配信日取配信页, ``release`` 实体优先; 封面与海报通販的排前 (实体版的竖版 / 横版更贴近
    实物), 配信的接后兜底; 其余字段以配信为主, 配信缺的用通販补 (通販页没有预告片).
    """
    release_digital = digital.release_digital or digital.release
    release_physical = mono.release_physical or mono.release
    return digital.model_copy(
        update={
            "release": release_physical or release_digital,
            "release_physical": release_physical,
            "release_digital": release_digital,
            "thumb_urls": _dedupe([*mono.thumb_urls, *digital.thumb_urls]),
            "poster_urls": _dedupe([*mono.poster_urls, *digital.poster_urls]),
            "title": digital.title or mono.title,
            "actors": digital.actors or mono.actors,
            "studio": digital.studio or mono.studio,
            "publisher": digital.publisher or mono.publisher,
            "runtime": digital.runtime or mono.runtime,
            "tags": digital.tags or mono.tags,
            "series": digital.series or mono.series,
            "plot": digital.plot or mono.plot,
            "directors": digital.directors or mono.directors,
            "extrafanart": digital.extrafanart or mono.extrafanart,
            "trailer_urls": digital.trailer_urls or mono.trailer_urls,
            "score": digital.score if digital.score is not None else mono.score,
            "score_max": digital.score_max if digital.score is not None else mono.score_max,
            "score_count": digital.score_count if digital.score is not None else mono.score_count,
        }
    )


def _dmm_release_date(value: str) -> str | None:
    """DMM 配信字段的 UTC 时间戳按日本标准时间 (UTC+09:00) 取日."""
    try:
        timestamp = datetime.fromisoformat(value.strip())
        if timestamp.utcoffset() == timedelta(0):
            return timestamp.astimezone(timezone(timedelta(hours=9))).date().isoformat()
    except ValueError, OverflowError:
        pass
    return normalize_calendar_date(value)


# 通販与レンタル页的评价人数 (「総評価数」), 类名前缀随页面代际为 d- 或 dcd-.
_REVIEW_COUNT_XPATH = "//p[contains(@class,'d-review__evaluates')]/strong/text()"

# 样品图块三代布局的地址位置: 通販的旧块在 a/@href, 新块与月額在 img/@src, レンタル在 img/@src.
_EXTRAFANART_SELECTORS = (
    "//div[@id='sample-image-block']/a/@href",
    "//a[@name='sample-image']/img/@data-lazy",
    "//a[@name='sample-image']/img/@src",
    "//div[@id='sample-image-block']//img/@src",
)
_EXTRAFANART_NUM_RE = re.compile(r"-(?P<num>\d+)\.jpg$")


def _high_res_sample(url: str | None) -> str | None:
    """样品图地址 → 高清剧照地址; 封面与其它非剧照地址返回 None.

    页面与 GraphQL 均返回中等尺寸 (`{cid}-N.jpg`), 高清副本统一为 `{cid}jp-N.jpg`;
    已是高清地址 (月額页带缩放参数) 时归一结果不变.
    """
    if not url:
        return None
    url = url.split("?", 1)[0].split("#", 1)[0]
    match = _EXTRAFANART_NUM_RE.search(url)
    if match is None:
        return None
    stem = url[: match.start()].removesuffix("jp")
    return f"{stem}jp-{match.group('num')}.jpg"


def _extrafanart_urls(html: Selector) -> list[str]:
    """样品图块 → 高清剧照地址; 封面与其它非剧照地址跳过."""
    urls: list[str] = []
    for raw in extract_all_texts(html, *_EXTRAFANART_SELECTORS):
        url = _high_res_sample(raw)
        if url is not None:
            urls.append(url)
    return urls


def _digital_extrafanart(images: Sequence[_DigitalSampleImage]) -> list[str]:
    """GraphQL 样品图 → 高清剧照地址; 不可放大的老片缺 largeImageUrl, 回退 imageUrl 归一."""
    urls: list[str] = []
    for image in images:
        url = _high_res_sample(image.largeImageUrl or image.imageUrl)
        if url is not None:
            urls.append(url)
    return urls


class DmmCrawler(Crawler):
    """``base_url`` 只决定检索页 (``/search/``) 与连通性探测的主机; GraphQL 接口与详情页主机取自检索结果与固定地址."""

    def __init__(self, client: HttpClient, config: SiteConfig | None = None, *, r18_db: R18Database | None = None):
        super().__init__(client, config)
        # 只读 r18 镜像: 检索结果里没有实体版时, 按 dvd_id 对应关系取通販 cid (Q105); 未配置时只靠推导.
        self._r18_db = r18_db

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.DMM,
            base_url="https://www.dmm.co.jp",
            urls=[
                "https://api.video.dmm.co.jp",
                "https://api.tv.dmm.co.jp",
                "https://api.tv.dmm.com",
            ],
            cookies={"age_check_done": "1"},
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = await self._search_urls(query)
        return urls[0] if urls else None

    @staticmethod
    def _exact_ids(number: str) -> frozenset[str]:
        """检索番号规范化后的 cid 两种形态 (五位零填充与去填充); 与 ``_search_urls`` 同一口径."""
        match = re.search(r"([a-z]+)-?(\d+)", number.lower())
        if not match:
            return frozenset()
        prefix, digits = match.group(1), match.group(2)
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]
        return frozenset({f"{prefix}{digits:0>5}", f"{prefix}{digits}"})

    @staticmethod
    def archive_urls(number: str) -> list[str]:
        """网页存档里按精确网址查快照用的详情页地址, 配信页在前 (cid 数字五位零填充), 通販 DVD 页在后 (三位).

        与 ``_exact_ids`` 同一口径拆番号 (去掉 >=5 位数字的前导 ``00``); DMM 当前已不提供的旧页只能靠 cid 形态猜地址.
        """
        match = re.search(r"([a-z]+)-?(\d+)", number.lower())
        if not match:
            return []
        prefix, digits = match.group(1), match.group(2)
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]
        # 补零写法 (SSIS-0834) 的真实 cid 是 ssis00834 / ssis834: 先去掉前导零再按各页的位数补.
        core = digits.lstrip("0") or "0"
        return [
            f"https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={prefix}{core:0>5}/",
            f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={prefix}{core:0>3}/",
        ]

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        """配信页优先作主来源; 同号通販页存在时一并抓取合并, 实体发售日与实体封面优先.

        通販页只补充, 抓取失败不影响配信页结果. 邻号不合并: 通販页的 cid 去掉厂商前缀后必须与检索番号精确相等.
        """
        t0 = time.monotonic()
        urls = await self._search_urls(query)
        if not urls:
            self.logger.warning("search miss", number=query.number)
            return None
        exact_ids = self._exact_ids(query.number)
        # 本次抓取内同一网址只抓一次: 按 hint 逐页探过的页, 选不中时回到原规则也不重抓.
        cache: dict[str, MediaMetadata | None] = {}
        picked = await self._pick_by_hint(urls, query.hint, options, cache) if query.hint is not None else None
        if picked is not None:
            # 同号有兄弟条目: 主来源是与 hint 吻合的那一页; 通販页逐个试到同一部片为止.
            assert query.hint is not None
            hint = query.hint
            primary, primary_page = picked
            self.logger.info("search hit by hint", number=query.number, url=primary)
            partner_url: str | None = None
            partner_page: MediaMetadata | None = None
            for candidate in self._mono_partners(primary, urls, exact_ids):
                fetched_page = (
                    await asyncio.gather(self._scrape_cached(candidate, options, cache), return_exceptions=True)
                )[0]
                if isinstance(fetched_page, BaseException):
                    self._note_partial("mono page failed, digital only", candidate, fetched_page)
                    continue
                # 通販页还要与 hint 没有冲突: 同号另一部片的实体页不能把它的发行日混进来.
                if (
                    isinstance(fetched_page, MediaMetadata)
                    and _same_film(primary_page, fetched_page)
                    and hint_conflict(fetched_page, hint) is None
                ):
                    partner_url, partner_page = candidate, fetched_page
                    break
            result = None
            if _parse_category(primary) in _MERGEABLE_PRIMARY:
                # 配信页片长与文件差得很远时改查实体版 (在 hint 选定的这一页之上叠加, 不改选页).
                result = await self._physical_if_digital_differs(
                    query, primary, primary_page, partner_url, partner_page, options, cache
                )
            if result is None:
                result = merge_digital_mono(primary_page, partner_page) if partner_page is not None else primary_page
        else:
            primary = urls[0]
            if (
                query.file_duration is not None
                and len(urls) > 1
                and self._mono_partner(primary, urls, exact_ids) is None
            ):
                # 没有实体页可核对、又知道文件时长: 在前几个候选里挑片长吻合的商品 (分割版 / 特别版 cid 后缀的排后), 抓过的页复用 ``cache``.
                chosen = await self._pick_by_duration(urls, query.file_duration, options, cache)
                if chosen is not None and chosen != primary:
                    self.logger.info("primary chosen by file duration", url=chosen, first=primary)
                    primary = chosen
                    urls = [chosen, *(u for u in urls if u != chosen)]
            self.logger.info("search hit", number=query.number, url=primary)

            partner = self._mono_partner(primary, urls, exact_ids)
            if partner is None:
                result = await self._scrape_cached(primary, options, cache)
                if _parse_category(primary) in _MERGEABLE_PRIMARY:
                    result = (
                        await self._physical_if_digital_differs(query, primary, result, None, None, options, cache)
                        or result
                    )
            else:
                candidates = self._primary_candidates(primary, urls, exact_ids)
                fetched = await asyncio.gather(
                    *(self._scrape_cached(url, options, cache) for url in [*candidates, partner]),
                    return_exceptions=True,
                )
                partner_result = fetched[-1]
                primary_url, primary_result = self._pick_primary(candidates, fetched[:-1], partner_result)
                result = await self._physical_if_digital_differs(
                    query, primary_url, primary_result, partner, partner_result, options, cache
                )
                if result is None:
                    result = self._combine(primary_url, partner, primary_result, partner_result)
        if result is not None and query.file_duration is not None:
            if query.file_duration.matches(result.runtime) is False:
                # 选中的商品片长与文件对不上: 搜索结果里同一部片的特典版等另有 cid (``1sdde00733v`` 一类后缀), 先改用片长吻合的那个版本 (Q157).
                edition = await self._edition_by_duration(primary, urls, query.file_duration, options, cache)
                if edition is not None:
                    primary, result = edition
            # 搜索结果里没有 (商品已下架) 时再按 r18 镜像 / 推导的 cid 找; 选中的就是特典版页面时补上版次记录.
            result = await self._edition_for_file(query, result, options, cache)
        elapsed = round(time.monotonic() - t0, 2)
        if result is None:
            self.logger.warning("scrape failed", number=query.number, url=primary, duration_s=elapsed)
        else:
            self.logger.info("scrape ok", number=query.number, title=result.title, duration_s=elapsed)
        return result

    async def _edition_for_file(
        self,
        query: SearchQuery,
        result: MediaMetadata,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> MediaMetadata:
        """选定页面的标称片长与文件对不上时, 找同一部片的特典版 / 分割版商品 (只在这时多发请求, 至多 ``_EDITION_PROBE_LIMIT`` 页).

        候选来自 r18 镜像里同一部片的商品 (配信的在前, 片长与文件吻合的在前); 镜像没配置或没给出特典版 / 分割版商品时,
        按选定页面的 cid 推导 ``v`` / ``ex`` / ``sp`` 后缀的同柜台页面. 抓到的页面片长与文件吻合才采用, 并带上 ``EditionRef``;
        都不吻合 / 抓不到 / 站点已下架 (SDDE-733 在 DMM 已查不到) 时保持原结果. 页面已是特典版 (搜索结果里直接选中了带后缀的商品)
        且片长吻合时只补上版次记录.
        """
        file_duration = query.file_duration
        if file_duration is None:
            return result
        verdict = file_duration.matches(result.runtime)
        if verdict is True:
            return self._annotate_special_page(query, result)
        if verdict is None:
            return result
        for url, kind, dvd_id in await self._edition_candidates(query, result):
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("edition page failed, skipped", url=url, error=str(exc))
                continue
            if page is None or file_duration.matches(page.runtime) is not True:
                continue
            cid = self._url_content_id(url) or ""
            if kind is None:
                # 推导出的 cid: 与选定页面的片长比, 按同一规则判定它是不是特典版 / 分割版.
                suffix = cid_suffix(query.number, cid) or ""
                kind = classify(
                    EditionProduct(product_id=cid, suffix=suffix, runtime=page.runtime, title=page.title),
                    [EditionProduct(product_id="", runtime=result.runtime)],
                )
                if kind not in (EditionKind.SPECIAL, EditionKind.SPLIT):
                    continue
            ref = EditionRef(
                kind=kind, product_id=cid, dvd_id=dvd_id, runtime=page.runtime, basis=EditionBasis.FILE_DURATION
            )
            self.logger.info("edition page matches file", number=query.number, url=url, kind=str(kind))
            return page.model_copy(update={"edition": ref, "number": result.number})
        return result

    def _annotate_special_page(self, query: SearchQuery, result: MediaMetadata) -> MediaMetadata:
        """选定的页面本身就是特典版商品 (cid 带 ``v`` / ``ex`` / ``sp`` 后缀或标题带特典标记): 补上版次记录, 其余不动."""
        if result.edition is not None or result.source_url is None:
            return result
        cid = self._url_content_id(result.source_url)
        suffix = cid_suffix(query.number, cid) if cid else None
        if (
            cid is None
            or suffix is None
            or not (suffix in SPECIAL_SUFFIXES or (suffix and special_title(result.title)))
        ):
            return result
        ref = EditionRef(
            kind=EditionKind.SPECIAL, product_id=cid, runtime=result.runtime, basis=EditionBasis.FILE_DURATION
        )
        return result.model_copy(update={"edition": ref})

    async def _edition_candidates(
        self, query: SearchQuery, result: MediaMetadata
    ) -> list[tuple[str, EditionKind | None, str | None]]:
        """(详情页地址, 版次, 品番) 的候选; 版次为 None 的是推导出来的, 抓到页面后再按片长判定."""
        products = await self._r18_edition_products(query.number)
        standards = [p for p in products if p.is_standard]
        picked: list[tuple[EditionProduct, EditionKind]] = []
        for product in products:
            kind = classify(product, standards)
            if not product.is_standard and kind in (EditionKind.SPECIAL, EditionKind.SPLIT):
                picked.append((product, kind))
        file_duration = query.file_duration
        assert file_duration is not None
        picked.sort(
            key=lambda item: (
                file_duration.matches(item[0].runtime) is not True,
                item[0].service != "digital",
                abs((item[0].runtime or 0) * 60 - file_duration.seconds),
                item[0].product_id,
            )
        )
        out: list[tuple[str, EditionKind | None, str | None]] = [
            (_edition_url(product), kind, product.dvd_id) for product, kind in picked[:_EDITION_PROBE_LIMIT]
        ]
        if out or result.source_url is None:
            return out
        base = self._url_content_id(result.source_url)
        category = _parse_category(result.source_url)
        if base is None or category not in (Category.DIGITAL, Category.MONO):
            return out
        service = "digital" if category is Category.DIGITAL else "mono"
        derived: list[tuple[str, EditionKind | None, str | None]] = [
            (_edition_url(EditionProduct(product_id=f"{base}{suffix}", service=service)), None, None)
            for suffix in sorted(SPECIAL_SUFFIXES)
        ]
        return derived[:_EDITION_PROBE_LIMIT]

    async def _r18_edition_products(self, number: str) -> list[EditionProduct]:
        """r18 镜像里这个番号同一部片的全部商品; 镜像未配置或查询失败返回空列表 (只记日志, 不影响刮削)."""
        if self._r18_db is None:
            return []
        try:
            async with self._r18_db.session() as session:
                rows = await R18Repository(session).find_edition_rows(number)
        except Exception as exc:
            self.logger.warning("r18 edition lookup failed", number=number, error=str(exc))
            return []
        return [to_product(number, row) for row in rows]

    async def _physical_if_digital_differs(
        self,
        query: SearchQuery,
        primary_url: str,
        primary: MediaMetadata | BaseException | None,
        partner_url: str | None,
        partner: MediaMetadata | BaseException | None,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> MediaMetadata | None:
        """同号的配信版与实体版可能是两部片 (MOON-003: 配信是总集编, 实体版才是单体片).

        文件片长已知、配信页标称片长与之相差很远 (``FileDuration.far_from``, 比片长核对容差严得多, 只差一点的同一部片
        不换) 时改用实体版: 通販页 (没有就按 cid 推导一个) 片长与文件吻合, 才不再用配信页片长. 实体版与配信页核对
        还是同一部片 (只是片长标得不同) 时照旧合并、仅片长取实体版; 不是同一部片才只用实体版. 实体版缺席 / 抓不到 /
        片长也对不上时返回 ``None``, 交回原合并流程. 拿不到文件片长或配信页没有片长时不判.
        """
        file_duration = query.file_duration
        if file_duration is None or not isinstance(primary, MediaMetadata):
            return None
        if file_duration.far_from(primary.runtime) is not True:
            return None
        derived = False
        if partner_url is None:
            found = await self._find_mono_page(query.number, file_duration, options, cache)
            if found is None:
                return None
            partner_url, partner, derived = found
        if not isinstance(partner, MediaMetadata) or file_duration.matches(partner.runtime) is not True:
            return None
        if query.hint is not None and (reason := hint_conflict(partner, query.hint)) is not None:
            # 同号有兄弟条目: 实体页是另一部片时不采用 (它的发行日与封面会混进这一部).
            self.logger.info("mono page conflicts with hint, ignored", url=partner_url, reason=reason)
            return None
        same = _same_film(primary, partner)
        fields = {
            "number": query.number,
            "digital": primary_url,
            "digital_runtime": primary.runtime,
            "mono": partner_url,
            "mono_runtime": partner.runtime,
            "same_film": same,
        }
        self.logger.info("digital runtime far from file, mono page matches", **fields)
        if derived:
            # 推导出的 cid 是猜的, 留一条 warning 方便事后核对.
            self.logger.warning("mono page found by derived cid", **fields)
            current().warning("dmm: mono page found by derived cid", **fields)
        if same:
            return merge_digital_mono(primary, partner).model_copy(update={"runtime": partner.runtime})
        return partner

    async def _find_mono_page(
        self,
        number: str,
        file_duration: FileDuration,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> tuple[str, MediaMetadata, bool] | None:
        """检索结果里没有实体版时找通販页: 先按 r18 镜像的 dvd_id 对应关系取 cid (厂牌前缀推不出来的也能找到),
        都不吻合再按番号推导一个 cid 兜底. 返回第一个片长与文件吻合的 (网址, 页面, 是否推导所得); 都不吻合返回 None (Q105)."""
        candidates = [(_mono_url(cid), False) for cid in await self._r18_mono_cids(number)]
        derived_url = self._physical_url(number)
        if derived_url is not None and all(url != derived_url for url, _ in candidates):
            candidates.append((derived_url, True))
        for url, derived in candidates:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("mono page failed", url=url, derived=derived, error=str(exc))
                continue
            if isinstance(page, MediaMetadata) and file_duration.matches(page.runtime) is True:
                return url, page, derived
        return None

    async def _r18_mono_cids(self, number: str) -> list[str]:
        """r18 镜像里这个番号的通販 cid; 镜像未配置或查询失败返回空列表 (只记日志, 不影响刮削)."""
        if self._r18_db is None:
            return []
        try:
            async with self._r18_db.session() as session:
                return await R18Repository(session).find_mono_content_ids(number)
        except Exception as exc:
            self.logger.warning("r18 mono lookup failed", number=number, error=str(exc))
            return []

    @staticmethod
    def _physical_url(number: str) -> str | None:
        """番号 → 通販页 cid 推导 (``1`` + 小写前缀 + 至少 3 位数字, 如 MOON-003 → 1moon003); 番号拆不出前缀与数字时没有."""
        match = re.search(r"([a-z]+)-?(\d+)", number.lower())
        if not match:
            return None
        prefix, digits = match.groups()
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]
        return _mono_url(f"1{prefix}{digits.zfill(3)}")

    def _primary_candidates(self, primary: str, urls: Sequence[str], exact_ids: frozenset[str]) -> list[str]:
        """与主来源同分类、cid 去前缀后与检索番号精确相等的候选 (含主来源本身, 保持搜索排序), 最多 3 个;
        主来源自己就是原样精确命中时只有它.

        同一番号在配信柜台可能有多个互不相干的作品 (``1moon00026`` 与 2011 年的 ``414moon00026``),
        排在最前的不一定是用户要的那一部.
        """
        category = _parse_category(primary)
        out = [primary]
        # 排在最前的候选 cid 已与番号原样精确相等时就是它, 带前缀的 (414moon00026 一类) 是别片, 不再抓.
        if self._url_content_id(primary) in exact_ids:
            return out
        for url in urls:
            if url == primary or _parse_category(url) is not category:
                continue
            content_id = self._url_content_id(url)
            if content_id is not None and self._strip_store_prefix(content_id) in exact_ids:
                out.append(url)
            if len(out) == _MAX_PRIMARY_CANDIDATES:
                break
        return out

    async def _pick_by_duration(
        self,
        urls: Sequence[str],
        file_duration: FileDuration,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> str | None:
        """前 ``_DURATION_PROBE_LIMIT`` 个候选里, 第一个标称片长与文件吻合的商品; 没有 (或都抓不到) 返回 None, 调用方照原排序."""
        head = list(urls[:_DURATION_PROBE_LIMIT])
        ordered = [u for u in head if not _SPLIT_CID_SUFFIX.search(u)] + [
            u for u in head if _SPLIT_CID_SUFFIX.search(u)
        ]
        for url in ordered:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("duration probe page failed, skipped", url=url, error=str(exc))
                continue
            if page is not None and file_duration.matches(page.runtime) is True:
                return url
        return None

    async def _edition_by_duration(
        self,
        primary: str,
        urls: Sequence[str],
        file_duration: FileDuration,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> tuple[str, MediaMetadata] | None:
        """候选里与 ``primary`` 同一部片的其他版本 (同厂牌前导、同前缀同数字, 只差零填充与字母后缀) 中, 片长与文件吻合的一个:
        配信页优先, 有同版本通販页时合并. 没有吻合的返回 None, 调用方保留原结果."""
        primary_cid = self._url_content_id(primary)
        if primary_cid is None:
            return None
        editions = [
            url
            for url in urls
            if url != primary
            and (cid := self._url_content_id(url)) is not None
            and cid != primary_cid
            and is_edition_of(cid, [primary_cid])
        ]
        editions.sort(key=lambda url: 0 if _parse_category(url) in _MERGEABLE_PRIMARY else 1)
        for url in editions[:_DURATION_PROBE_LIMIT]:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("edition probe page failed, skipped", url=url, error=str(exc))
                continue
            if page is None or file_duration.matches(page.runtime) is not True:
                continue
            edition_cid = self._url_content_id(url) or ""
            partner = next(
                (
                    u
                    for u in editions
                    if u != url
                    and _parse_category(u) is Category.MONO
                    and _cid_suffix(self._url_content_id(u) or "") == _cid_suffix(edition_cid)
                ),
                None,
            )
            result: MediaMetadata = page
            if partner is not None and _parse_category(url) in _MERGEABLE_PRIMARY:
                try:
                    partner_page = await self._scrape_cached(partner, options, cache)
                except Exception as exc:
                    self._note_partial("mono page failed, digital only", partner, exc)
                    partner_page = None
                if partner_page is not None and _same_film(page, partner_page):
                    result = merge_digital_mono(page, partner_page)
            self.logger.info("edition chosen by file duration", url=url, replaced=primary, runtime=page.runtime)
            return url, result
        return None

    def _pick_primary(
        self,
        candidates: Sequence[str],
        results: Sequence[MediaMetadata | BaseException | None],
        partner: MediaMetadata | BaseException | None,
    ) -> tuple[str, MediaMetadata | BaseException | None]:
        """多个候选时优先选与通販页核对为同一部片的那个; 都不是 (或通販页不可用) 时按原排序取第一个."""
        if len(candidates) > 1 and isinstance(partner, MediaMetadata):
            for url, result in zip(candidates, results, strict=True):
                if isinstance(result, MediaMetadata) and _same_film(result, partner):
                    if url != candidates[0]:
                        self.logger.info("primary candidate chosen by mono partner", url=url, first=candidates[0])
                    return url, result
        return candidates[0], results[0]

    async def _scrape_cached(
        self, url: str, options: FetchOptions | None, cache: dict[str, MediaMetadata | None]
    ) -> MediaMetadata | None:
        """``_scrape`` 加本次抓取内的缓存: 成功的结果 (含没有数据) 按网址记下, 异常不记."""
        if url not in cache:
            with capture_detail():
                cache[url] = await self._scrape(url, options)
        return cache[url]

    async def _pick_by_hint(
        self,
        urls: Sequence[str],
        hint: SearchHint,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> tuple[str, MediaMetadata] | None:
        """按搜索优先序逐页抓取 (至多 ``_HINT_PROBE_LIMIT`` 页), 分两轮挑与 hint 吻合的页.

        第一轮要年份完全相同 (遇到就停, 不再抓后面的页); 第二轮在已抓到的页里找年份差一年的 (跨年发售), 此时要片商或
        演员佐证. hint 没有年份时只认演员相符, 不凭片商选页. 单页抓取出任何异常都当作这页没中 (记警告) 继续下一页.
        都不吻合返回 None, 由调用方按原规则取第一页 (已抓到的页复用 ``cache``), 再由聚合层的通用兜底判定要不要丢弃.
        """
        probed: list[tuple[str, MediaMetadata]] = []
        for url in urls[:_HINT_PROBE_LIMIT]:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("hint probe page failed, skipped", url=url, error=str(exc))
                continue
            if page is None:
                continue
            probed.append((url, page))
            if hint.year is not None and year_gap(page, hint) == 0 and hint_conflict(page, hint) is None:
                return url, page
        for url, page in probed:
            if hint.year is None:
                if hint_conflict(page, hint) is None and actors_match(page, hint):
                    return url, page
            elif hint_matches(page, hint):
                return url, page
        return None

    def _combine(
        self,
        primary_url: str,
        partner_url: str,
        primary: MediaMetadata | BaseException | None,
        partner: MediaMetadata | BaseException | None,
    ) -> MediaMetadata | None:
        """两页结果合并; 一页缺席时用另一页并记局部失败, 两页都不是同一部片时只用主来源."""
        partner_usable = partner if isinstance(partner, MediaMetadata) else None
        if not isinstance(primary, MediaMetadata):
            if partner_usable is not None:
                self._note_partial("digital page empty or failed, mono only", primary_url, primary)
                return partner_usable
            if isinstance(primary, BaseException):
                raise primary
            return None
        if partner_usable is None:
            self._note_partial(
                "mono page failed, digital only", partner_url, partner if isinstance(partner, BaseException) else None
            )
            return primary
        if not _same_film(primary, partner_usable):
            self._note_partial("mono page is not the same film, digital only", partner_url, None)
            return primary
        return merge_digital_mono(primary, partner_usable)

    def _note_partial(self, message: str, url: str, error: BaseException | None) -> None:
        detail = str(error) if error is not None else ""
        self.logger.warning(message, url=url, error=detail)
        current().warning(f"dmm: {message}", url=url, error=detail)

    def _mono_partner(self, primary: str, urls: Sequence[str], exact_ids: frozenset[str]) -> str | None:
        """主来源之外与检索番号精确同号的通販页; 主来源本身是通販页或不适合合并时没有."""
        partners = self._mono_partners(primary, urls, exact_ids)
        return partners[0] if partners else None

    def _mono_partners(self, primary: str, urls: Sequence[str], exact_ids: frozenset[str]) -> list[str]:
        """``_mono_partner`` 的全部候选, 同一排序."""
        if _parse_category(primary) not in _MERGEABLE_PRIMARY:
            return []
        matches: list[str] = []
        for url in urls:
            if _parse_category(url) is not Category.MONO:
                continue
            content_id = self._url_content_id(url)
            if content_id is not None and self._strip_store_prefix(content_id) in exact_ids:
                matches.append(url)
        # 普通版优先于 d\d+ 前缀的限定版; 同类保持搜索排序.
        matches.sort(key=lambda url: 1 if re.match(r"d\d+", self._url_content_id(url) or "") else 0)
        return matches

    async def _search_urls(self, query: SearchQuery) -> list[str]:
        """按选择键从高到低排序的全部同号候选详情地址."""
        number = query.number
        number_lower = number.lower()

        # 拆出前缀与数字.
        match = re.search(r"([a-z]+)-?(\d+)", number_lower)
        if not match:
            return []
        prefix = match.group(1)
        digits = match.group(2)

        # 数字 >=5 位且以 00 开头时去掉前导 00 (DMM cid 填充).
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]

        # 搜索变体: 五位零填充与去填充.
        number_00 = f"{prefix}{digits:0>5}"
        number_no_00 = f"{prefix}{digits}"

        search_urls = [
            f"{self.base_url}/search/=/searchstr={number_00}/sort=ranking/",
            f"{self.base_url}/search/=/searchstr={number_no_00}/sort=ranking/",
        ]

        all_urls: set[str] = set()
        last_error: RequestError | None = None
        any_ok = False
        for search_url in search_urls:
            try:
                text = await self.client.get_html(search_url, cookies=self.cookies)
            except RequestError as exc:
                last_error = exc
                continue
            any_ok = True
            html = Selector(text=text)
            found = self._parse_search_results(html, prefix, digits)
            all_urls.update(found)
            if all_urls:
                break

        if not all_urls:
            if not any_ok and last_error is not None:
                raise last_error
            return []

        # 选择键依次为分类优先级、与规范化检索番号完全相等、URL 字典序, 末位键消除 set 迭代顺序的影响.
        exact_ids = frozenset({number_00, number_no_00})
        return sorted(all_urls, key=lambda u: self._selection_key(u, exact_ids), reverse=True)

    def _parse_search_results(self, html: Selector, prefix: str, digits: str) -> list[str]:
        # 详情 URL 嵌在 script 里, 同时试转义与非转义两种 JSON 写法.
        raw_urls = set(html.re(r'detailUrl\\":\\"(.*?)\\"'))
        if not raw_urls:
            raw_urls = set(html.re(r'"detailUrl":"(.*?)"'))

        if not raw_urls:
            return []

        n_padded = f"{prefix}{digits:0>5}"
        n_short = f"{prefix}{digits}"

        results = []
        for raw_url in raw_urls:
            try:
                url = raw_url.encode("utf-8").decode("unicode_escape")
            except UnicodeDecodeError, ValueError:
                url = raw_url
            if re.search(rf"[^a-z]{re.escape(n_padded)}[^0-9]", url) or re.search(
                rf"[^a-z]{re.escape(n_short)}[^0-9]", url
            ):
                results.append(url)

        return results

    @staticmethod
    def _selection_key(url: str, exact_ids: frozenset[str]) -> tuple[int, int, str]:
        """候选选择键, 值大者优先: 分类优先级 > 番号完全相等 > URL 字典序.

        ``exact_ids`` 为检索番号的零填充与去填充两种形态. 详情 URL 的内容标识原样或去掉站点前缀后
        与之相等时, 优先于 ``sora00652a`` / ``118abp313dod`` 一类带后缀变体. 末位键保证同优先级
        同精确度下仍有确定结果.
        """
        priority = _CATEGORY_PRIORITY.get(_parse_category(url), 0)
        content_id = DmmCrawler._url_content_id(url)
        exact = 1 if content_id is not None and {content_id, _strip_cid_prefix(content_id)} & exact_ids else 0
        return (priority, exact, url)

    @staticmethod
    def _url_content_id(url: str) -> str | None:
        """从详情 URL 提取内容标识并转小写; 取 cid / id / content 查询参数."""
        match = re.search(r"(?:cid|id|content)=([^/&?]+)", url)
        return match.group(1).lower() if match else None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        category = _parse_category(url)
        match category:
            case Category.FANZA_TV:
                return await self._scrape_fanza_tv(url)
            case Category.DMM_TV:
                return await self._scrape_dmm_tv(url)
            case Category.DIGITAL:
                return await self._scrape_digital(url, self.cookies)
            case Category.MONO | Category.PRIME | Category.MONTHLY:
                return await self._scrape_mono(url, self.cookies)
            case Category.RENTAL:
                return await self._scrape_rental(url, self.cookies)
            case _:
                return None

    async def _scrape_digital(self, url: str, cookies: dict[str, str]) -> MediaMetadata | None:
        cid_match = re.search(r"(?:cid|id)=([^/&?]+)", url)
        if not cid_match:
            return None
        cid = cid_match.group(1)

        response = await self.client.post_json("https://api.video.dmm.co.jp/graphql", json=digital_payload(cid))

        try:
            resp = DigitalResponse.model_validate(response)
        except ValidationError as e:
            self.logger.debug("digital response parse failed", error=str(e))
            raise SourceError(FailureReason.PARSE_ERROR, detail=parse_detail(e)) from e

        data = resp.data.ppvContent
        if data is None or not data.title:
            return None

        runtime = int(data.duration / 60) if data.duration else None

        extrafanart = _digital_extrafanart(data.sampleImages)

        sample_movie = data.sample2DMovie
        trailer_urls = [sample_movie.highestMovieUrl] if sample_movie and sample_movie.highestMovieUrl else []

        # 素人条目只有 mediumUrl (jp.jpg), 没有 largeUrl; 这一张同时作封面与海报.
        package_image = data.packageImage
        thumb_url = (package_image.largeUrl or package_image.mediumUrl) if package_image else None
        thumb_urls = [thumb_url] if thumb_url else []
        poster_urls = [package_image.mediumUrl] if package_image and package_image.mediumUrl else []

        number = self._cid_to_number(cid, retail=False)
        release = _dmm_release_date(data.deliveryStartDate)

        return MediaMetadata(
            number=number,
            title=data.title or None,
            actors=film_actors(a.name for a in data.actresses if a.name),
            studio=data.maker.name if data.maker else None,
            publisher=data.label.name if data.label else None,
            release=release,
            release_digital=release,
            runtime=runtime,
            tags=[g.name for g in data.genres if g.name],
            series=data.series.name if data.series else None,
            series_id=data.series.id if data.series else None,
            plot=data.description or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            trailer_urls=trailer_urls,
            score=resp.data.reviewSummary.average if resp.data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=resp.data.reviewSummary.total if resp.data.reviewSummary else None,
            directors=[d.name for d in data.directors if d.name],
            extrafanart=extrafanart,
            source_url=url,
            external_id=url,
        )

    # following-sibling::dd[1] 只取紧邻的 dd, 避免跨字段匹配.
    _DD_SPAN = "following-sibling::dd[1]//span[@class='content-detail__text']/text()"
    _DD_TEXT = "following-sibling::dd[1]/text()"
    # monthly 同时渲染 #multi-column / #single-column 两套相同信息; 全页 //dt 会翻倍.
    # extract_* 按选择器顺序取首个有结果者, 先 multi 再 single, 最后回退旧 table.
    _DETAIL_MULTI = "//*[@id='multi-column']"
    _DETAIL_SINGLE = "//*[@id='single-column']"

    async def _scrape_mono(self, url: str, cookies: dict[str, str]) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=cookies)
        html = Selector(text=text)

        cid_match = re.search(r"(?:cid|id)=([^/&?]+)", url)
        number_raw = cid_match.group(1) if cid_match else ""
        # 只有 mono 柜台给通販 cid; 月額 / プレミアム 的 cid 与配信同形.
        number = self._cid_to_number(number_raw, retail=_parse_category(url) is Category.MONO)

        _dd_span = self._DD_SPAN
        _dd_text = self._DD_TEXT
        _multi = self._DETAIL_MULTI
        _single = self._DETAIL_SINGLE

        # 标题; 无 h1 时回退 JSON-LD.
        title = extract_text(html, "//h1/text()", '//h1[@id="title"]/text()', '//h1[@class="item fn bold"]/text()')
        if not title:
            json_ld_text = extract_text(html, '//script[@type="application/ld+json"]/text()')
            if json_ld_text:
                try:
                    ld = json.loads(json_ld_text)
                    title = ld.get("name", "")
                except KeyError, TypeError, ValueError:
                    pass

        # 通販柜台的「発売日」是实体版发售日; 月額 / プレミアム 页的「配信開始日」是配信日.
        digital_raw = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'配信開始日')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'配信開始日')]/{_dd_span}",
            "//td[contains(text(),'配信開始日')]/following-sibling::td/text()",
        )
        sale_raw = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'発売日')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'発売日')]/{_dd_span}",
            "//td[contains(text(),'発売日')]/following-sibling::td/text()",
            "//th[contains(text(),'発売日')]/following-sibling::td/text()",
        )
        digital = self._parse_release(digital_raw)
        sale = self._parse_release(sale_raw)
        if _parse_category(url) is Category.MONO:
            release_physical, release_digital = sale, digital
        else:
            release_physical, release_digital = None, digital or sale
        release = release_physical or release_digital

        runtime = self._parse_runtime(
            extract_text(
                html,
                f"{_multi}//dt[contains(text(),'収録時間')]/{_dd_text}",
                f"{_single}//dt[contains(text(),'収録時間')]/{_dd_text}",
                "//td[contains(text(),'収録時間')]/following-sibling::td/text()",
                "//th[contains(text(),'収録時間')]/following-sibling::td/text()",
            )
        )

        studio = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'メーカー')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'メーカー')]/{_dd_span}",
            "//td[contains(text(),'メーカー')]/following-sibling::td/a/text()",
        )
        publisher = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'レーベル')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'レーベル')]/{_dd_span}",
            "//td[contains(text(),'レーベル')]/following-sibling::td/a/text()",
        )
        series = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'シリーズ')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'シリーズ')]/{_dd_span}",
            "//td[contains(text(),'シリーズ')]/following-sibling::td/a/text()",
            "//th[contains(text(),'シリーズ')]/following-sibling::td/a/text()",
        )
        directors = extract_all_texts(
            html,
            f"{_multi}//dt[contains(text(),'監督')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'監督')]/{_dd_span}",
            "//td[contains(text(),'監督')]/following-sibling::td/a/text()",
            "//th[contains(text(),'監督')]/following-sibling::td/a/text()",
        )
        actors = extract_all_texts(
            html,
            f"{_multi}//dt[contains(text(),'出演者')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'出演者')]/{_dd_span}",
            "//span[@id='performer']/a/text()",
            "//td[@id='fn-visibleActor']/div/a/text()",
            "//td[contains(text(),'出演者')]/following-sibling::td/a/text()",
        )
        actors = drop_ui_labels(actors)
        performer_url = _performer_fragment_url(html, url, number_raw)
        if performer_url is not None:
            try:
                full = _performer_fragment_names(await self.client.get_html(performer_url, cookies=cookies))
            except (RequestError, SourceError) as error:  # 补抓失败不影响详情页其余字段, 退回页面直接列出的演员
                self.logger.warning("performer list fetch failed", url=performer_url, error=str(error))
            else:
                if len(full) > len(actors):
                    actors = full
        tags = extract_all_texts(
            html,
            f"{_multi}//dt[contains(text(),'ジャンル')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'ジャンル')]/{_dd_span}",
            "//td[contains(text(),'ジャンル')]/following-sibling::td/a/text()",
        )

        # 封面: 优先 JSON-LD image, 再回退 og:image; 两者都只给标准 CDN 地址.
        cover_url = ""
        json_ld_text = extract_text(html, '//script[@type="application/ld+json"]/text()')
        if json_ld_text:
            try:
                ld = json.loads(json_ld_text)
                img = ld.get("image", "")
                cover_url = img if isinstance(img, str) else (img[0] if isinstance(img, list) and img else "")
            except KeyError, TypeError, ValueError:
                pass
        if not cover_url:
            cover_url = extract_text(html, '//meta[@property="og:image"]/@content') or ""
        cover_url = cover_url.replace("ps.jpg", "pl.jpg")

        # 页面只引用标准 CDN, 高清副本由 dmm_cdn 推导; 竖版海报取 ps 形态.
        thumb_urls = image_candidates(cover_url) if cover_url else []
        poster_urls = poster_candidates(cover_url)

        extrafanart = _extrafanart_urls(html)

        plot = "\n".join(extract_all_texts(html, CSSSelector(".wrapper-detailContents~div>p.mg-b20::text")))

        score_text = extract_text(
            html,
            "//p[contains(@class,'d-review__average')]/strong/text()",
            '//script[@type="application/ld+json"]/text()',
        )
        score = self._parse_score(score_text)
        score_count = self._parse_count(extract_text(html, _REVIEW_COUNT_XPATH))
        if score is None and json_ld_text:
            try:
                ld = json.loads(json_ld_text)
                rating = ld.get("aggregateRating", {})
                if rating.get("ratingValue") is not None:
                    score = float(rating["ratingValue"])
            except KeyError, TypeError, ValueError:
                pass

        return MediaMetadata(
            number=number,
            title=title or None,
            actors=film_actors(actors),
            studio=studio or None,
            publisher=publisher or None,
            release=release,
            release_physical=release_physical,
            release_digital=release_digital,
            runtime=runtime,
            tags=tags,
            series=series or None,
            plot=plot or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            score=score,
            score_max=_SCORE_MAX,
            score_count=score_count,
            directors=directors,
            extrafanart=extrafanart,
            source_url=url,
            external_id=url,
        )

    async def _scrape_rental(self, url: str, cookies: dict[str, str]) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=cookies)
        html = Selector(text=text)

        cid_match = re.search(r"(?:cid|id)=([^/&?]+)", url)
        number_raw = cid_match.group(1) if cid_match else ""
        number = self._cid_to_number(number_raw, retail=True)

        title = extract_text(html, '//h1[@id="title"]/text()', '//h1[@class="item fn bold"]/text()')
        runtime = self._parse_runtime(
            extract_text(
                html,
                "//td[contains(text(),'収録時間')]/following-sibling::td/text()",
                "//th[contains(text(),'収録時間')]/following-sibling::td/text()",
            )
        )
        studio = extract_text(html, "//td[contains(text(),'メーカー')]/following-sibling::td/a/text()")
        publisher = extract_text(html, "//td[contains(text(),'レーベル')]/following-sibling::td/a/text()")
        series = extract_text(html, "//td[contains(text(),'シリーズ')]/following-sibling::td/a/text()")
        directors = extract_all_texts(html, "//td[contains(text(),'監督')]/following-sibling::td/a/text()")
        actors = extract_all_texts(
            html, "//span[@id='performer']/a/text()", "//td[contains(text(),'出演者')]/following-sibling::td/a/text()"
        )
        actors = drop_ui_labels(actors)
        tags = extract_all_texts(html, "//td[contains(text(),'ジャンル')]/following-sibling::td/a/text()")

        # 页面只引用标准 CDN, 高清副本由 dmm_cdn 推导; 竖版海报取 ps 形态.
        cover_url = extract_text(html, '//meta[@property="og:image"]/@content').replace("ps.jpg", "pl.jpg")
        thumb_urls = image_candidates(cover_url) if cover_url else []
        poster_urls = poster_candidates(cover_url)

        extrafanart = _extrafanart_urls(html)
        plot = extract_text(html, CSSSelector(".clear p::text"))
        score_text = extract_text(html, "//p[contains(@class,'d-review__average')]/strong/text()")
        score = self._parse_score(score_text)
        score_count = self._parse_count(extract_text(html, _REVIEW_COUNT_XPATH))

        return MediaMetadata(
            number=number,
            title=title or None,
            actors=film_actors(actors),
            studio=studio or None,
            publisher=publisher or None,
            release=None,  # rental 页无有效发售日.
            runtime=runtime,
            tags=tags,
            series=series or None,
            plot=plot or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            score=score,
            score_max=_SCORE_MAX,
            score_count=score_count,
            directors=directors,
            extrafanart=extrafanart,
            source_url=url,
            external_id=url,
        )

    async def _scrape_fanza_tv(self, url: str) -> MediaMetadata | None:
        cid_match = re.search(r"content=([^&/]+)", url)
        if not cid_match:
            return None
        cid = cid_match.group(1)

        response = await self.client.post_json("https://api.tv.dmm.co.jp/graphql", json=fanza_tv_payload(cid))

        try:
            resp = FanzaTvResponse.model_validate(response)
        except ValidationError as e:
            self.logger.debug("fanza tv response parse failed", error=str(e))
            raise SourceError(FailureReason.PARSE_ERROR, detail=parse_detail(e)) from e

        plus = resp.data.fanzaTvPlus
        if plus is None:
            return None

        data = plus.content
        if data is None or not data.title:
            return None

        release = _dmm_release_date(data.startDeliveryAt)
        sample_movie = data.sampleMovie
        trailer_url = self._derive_fanza_trailer(sample_movie.url) if sample_movie else None

        play_info = data.playInfo
        runtime = int(play_info.duration / 60) if play_info and play_info.duration else None

        extrafanart = [sp.imageLarge for sp in data.samplePictures if sp.imageLarge]

        return MediaMetadata(
            number=cid,
            title=data.title,
            actors=film_actors(a.name for a in data.actresses if a.name),
            studio=data.maker.name if data.maker else None,
            publisher=data.label.name if data.label else None,
            release=release,
            release_digital=release,
            runtime=runtime,
            tags=[g.name for g in data.genres if g.name],
            series=data.series.name if data.series else None,
            plot=data.description or None,
            poster_urls=[data.packageImage] if data.packageImage else [],
            thumb_urls=[data.packageLargeImage] if data.packageLargeImage else [],
            trailer_urls=[trailer_url] if trailer_url else [],
            score=data.reviewSummary.averagePoint if data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=data.reviewSummary.reviewerCount if data.reviewSummary else None,
            directors=[d.name for d in data.directors if d.name],
            extrafanart=extrafanart,
            source_url=url,
            external_id=url,
        )

    async def _scrape_dmm_tv(self, url: str) -> MediaMetadata | None:
        season_match = re.search(r"seasonId=(\d+)", url)
        if not season_match:
            return None
        season_id = season_match.group(1)

        response = await self.client.post_json("https://api.tv.dmm.com/graphql", json=dmm_tv_payload(season_id))

        try:
            resp = DmmTvResponse.model_validate(response)
        except ValidationError as e:
            self.logger.debug("dmm tv response parse failed", error=str(e))
            raise SourceError(FailureReason.PARSE_ERROR, detail=parse_detail(e)) from e

        data = resp.data.video
        if data is None or not data.titleName:
            return None

        release = _dmm_release_date(data.startPublicAt)
        directors = [s.staffName for s in data.staffs if s.roleName == "監督"]
        studio_candidates = [
            s.staffName for s in data.staffs if s.roleName in ("制作プロダクション", "制作", "制作著作")
        ]
        studio = studio_candidates[0] if studio_candidates else None

        return MediaMetadata(
            number="",  # DMM TV 不暴露与其它分类相同的 cid.
            title=data.titleName,
            actors=film_actors((c.actorName for c in data.casts if c.actorName), gender=ActorGender.UNKNOWN),
            studio=studio,
            publisher=studio,
            release=release,
            release_digital=release,
            runtime=None,
            tags=[g.name for g in data.genres if g.name],
            plot=data.description or None,
            poster_urls=[data.keyVisualImage] if data.keyVisualImage else [],
            thumb_urls=[data.packageImage] if data.packageImage else [],
            score=data.reviewSummary.averagePoint if data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=data.reviewSummary.reviewerCount if data.reviewSummary else None,
            directors=directors,
            source_url=url,
            external_id=url,
        )

    #: 系列接口只接受来自视频站的请求.
    _GRAPHQL_URL = "https://api.video.dmm.co.jp/graphql"
    _GRAPHQL_HEADERS: ClassVar[dict[str, str]] = {"origin": "https://video.dmm.co.jp"}

    @staticmethod
    def content_number(cid: str, *, retail: bool) -> str:
        """cid → 番号; 供系列清单把配信 / 通販行换成与刮削一致的番号."""
        return DmmCrawler._cid_to_number(cid, retail=retail)

    async def _graphql(self, payload: dict) -> object:
        """应答体带 ``errors`` 时抛 ``API_ERROR``: 筛选被拒也会返回 ``data: null``, 不能当成「没有结果」."""
        response = await self.client.post_json(self._GRAPHQL_URL, json=payload, headers=self._GRAPHQL_HEADERS)
        if isinstance(response, dict) and response.get("errors"):
            raise SourceError(FailureReason.API_ERROR, detail=str(response["errors"])[:200], url=self._GRAPHQL_URL)
        return response

    async def series_of_content(self, cid: str) -> SeriesRef | None:
        """配信 cid 所属的系列; 内容不存在或没有系列返回 None."""
        response = await self._graphql(series_of_content_payload(cid))
        try:
            resp = SeriesOfContentResponse.model_validate(response)
        except ValidationError as e:
            raise SourceError(FailureReason.PARSE_ERROR, detail=parse_detail(e)) from e
        content = resp.data.ppvContent
        if content is None or content.series is None or not content.series.id:
            return None
        return SeriesRef(id=content.series.id, name=content.series.name)

    async def series_works(self, series_id: str) -> list[SeriesWork]:
        """系列下的全部配信作品, 按配信日升序; 单页 100 部, 按 offset 翻到 ``totalCount``."""
        works: list[SeriesWork] = []
        offset = 0
        while True:
            response = await self._graphql(series_works_payload(series_id, offset))
            try:
                resp = SeriesWorksResponse.model_validate(response)
            except ValidationError as e:
                raise SourceError(FailureReason.PARSE_ERROR, detail=parse_detail(e)) from e
            page = resp.data.legacySearchPPV
            if page is None:
                raise SourceError(FailureReason.PARSE_ERROR, detail="data.legacySearchPPV", url=self._GRAPHQL_URL)
            for content in page.result.contents:
                package = content.packageImage
                works.append(
                    SeriesWork(
                        number=self._cid_to_number(content.id, retail=False),
                        content_id=content.id,
                        title=content.title or None,
                        release=_dmm_release_date(content.deliveryStartAt) if content.deliveryStartAt else None,
                        cover_url=(package.largeUrl or package.mediumUrl) if package else None,
                        actors=[a.name for a in content.actresses if a.name],
                    )
                )
            offset += SERIES_PAGE_SIZE
            if not page.result.contents or offset >= page.result.pageInfo.totalCount:
                return works

    @staticmethod
    def _strip_store_prefix(cid: str) -> str:
        """去掉通販 / レンタル cid 在番号前多出的厂商代码与限定版标记 (118abf295 / d2gvh891).

        去掉后不是字母开头时保持原样: 数字开头的番号只出现在配信柜台 (13dsvr01968), 不走这里.
        """
        cleaned = re.sub(r"^(?:d\d+|\d+)", "", cid)
        return cleaned if cleaned[:1].isalpha() else cid

    @staticmethod
    def _cid_to_number(cid: str, *, retail: bool) -> str:
        """cid → 番号; 无法判定时返回 cid 大写.

        ``retail`` 为通販 / レンタル cid: 番号前带厂商代码 (118abf295) 或限定版标记 (d2gvh891),
        番号按原位数保留 (1sods098 → SODS-098). 配信与月額柜台的 cid 无前缀, 编号是 5 位补零,
        去掉补零 (ssis00497 → SSIS-497); 数字开头的番号也只在这里出现 (13dsvr01968 → 13DSVR-1968).
        """
        cleaned = DmmCrawler._strip_store_prefix(cid) if retail else cid
        # 去掉 n_709 / h_068 一类前缀与 so/sp 等后缀, 再拆出 PREFIX-数字.
        cleaned = re.sub(r"^[a-z]_\d+", "", cleaned)
        cleaned = re.sub(r"(so|sp|tk|hd|hhb|hib)$", "", cleaned)

        match = re.match(r"(\d*[a-z]+)(0*)(\d+)", cleaned)
        if not match:
            return cid.upper()
        prefix, zeros, digits = match.groups()
        return f"{prefix.upper()}-{zeros + digits if retail else digits}"

    @staticmethod
    def _parse_runtime(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _parse_release(text: str) -> str | None:
        if not text:
            return None
        text = text.replace("/", "-")
        match = re.search(r"(\d{4}-\d{1,2}-\d{1,2})", text)
        return match.group(1) if match else None

    @staticmethod
    def _parse_count(text: str) -> int | None:
        """评分人数: 非整数或非正数视为没有."""
        try:
            count = int(text.strip().replace(",", ""))
        except ValueError:
            return None
        return count if count > 0 else None

    @staticmethod
    def _parse_score(text: str) -> float | None:
        if not text:
            return None
        text = text.replace("点", "")
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _derive_fanza_trailer(hls_url: str) -> str | None:
        # HLS playlist → litevideo 直链 MP4: 换路径并把 playlist.m3u8 换成 {cid}_sm_w.mp4.
        if not hls_url:
            return None
        mp4_url = hls_url.replace("hlsvideo", "litevideo")
        cid_match = re.search(r"/([^/]+)/playlist\.m3u8", mp4_url)
        if not cid_match:
            return None
        cid = cid_match.group(1)
        return mp4_url.replace("playlist.m3u8", f"{cid}_sm_w.mp4")
