"""按 URL 分类路由到 digital / mono / rental / Fanza TV / DMM TV 解析器."""

import asyncio
import difflib
import json
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar  # (fork)
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urljoin

from parsel import Selector
from pydantic import ValidationError

from ... import task_issues  # (fork)
from ...enums import ActorGender, SiteName
from ...net.errors import FailureReason, SourceError, parse_detail
from ...observability import current
from ...parsing.actor_name import drop_ui_labels
from ...utils.dates import normalize_calendar_date
from ...utils.trailer_quality import DMM_WIDE_TIERS  # (fork)
from .. import partial
from ..base import Crawler, CrawlerProfile
from ..editions import (
    SPECIAL_SUFFIXES,
    EditionBasis,
    EditionKind,
    EditionRef,
    cid_edition_kind,
    cid_format_kind,
    cid_suffix,
    image_cid,
    is_reissue_cid,
    late_enough_for_reissue,
    marker_kind,
    parse_cid,
    parse_day,
)
from ..hint import actors_match, hint_conflict, hint_matches, release_years, year_gap
from ..http import RequestError, capture_detail, keep_search_pages, record_direct_page
from ..models import (
    FetchOptions,
    FileDuration,
    MediaMetadata,
    SearchHint,
    SearchQuery,
    SeriesRef,
    SeriesWork,
    film_actors,
    film_actors_with_ids,
)
from ..parsing import CSSSelector, extract_all_texts, extract_text
from ..preferred_id import cid_of, is_physical_page, preferred_for, same_product
from ..r18dev.database import report_read_failure  # (fork)
from ..r18dev.repository import R18Repository
from ..same_number import (
    Candidate,
    Selection,
    hint_supports,
    is_distinct,
    path_clue,
    path_segments,
    report_undecided,
    select_by_evidence,
    year_clue,
)
from ..work_number import split_cid_number, split_digital_cid
from . import dmm_mono_series  # (fork) 通販柜台的系列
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
from .dmm_cdn import PICS_CDN, image_candidates, poster_candidates
from .dmm_editions import EditionHooks, resolve_edition
from .dmm_variant_stills import merge_variant_stills, variant_urls  # (fork) 上游 PR #921

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient
    from ..r18dev import R18Database

#: 同号有兄弟条目时, 为找到与 hint 吻合的页面最多抓取的候选页数.
_HINT_PROBE_LIMIT = 4
#: (fork) 没有站点配置时, 检索没有结果按 DVD 商品编号试开的通販页数 (同 ``SiteConfig.search_miss_cid_probes`` 的默认值).
_MIRROR_ERROR: ContextVar[SourceError | None] = ContextVar("amane_dmm_mirror_error", default=None)
"""(fork) 本次抓取里 r18 镜像查通販编号没查成的原因."""
_MIRROR_MONO_PROBES = 2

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


def _mono_url(cid: str) -> str:  # (fork)
    """通販 DVD 详情页地址."""
    return f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={cid}/"


def _strip_cid_prefix(content_id: str) -> str:
    """去掉内容标识前的站点前缀, 只留番号段.

    DMM 的内容标识不是整齐的 ``番号 + 零填充``: 数字版常带 ``1`` 前缀 (``1sgki00013``),
    有的带 ``118`` / ``13``, 月额与素人站带 ``h_086`` 一类. 不剥掉就和检索番号对不上,
    同番号的旁支 (``1sgki00013c``) 反而因为字典序更大被选中.

    只在前缀后面紧跟字母时剥离, 纯数字标识不受影响.
    """
    return re.sub(r"^(?:h_\d+|\d+)(?=[a-z])", "", content_id.lower())


def _same_number_cid(content_id: str, exact_ids: frozenset[str]) -> bool:
    """商品编号 (去掉店铺前缀、不带版次后缀) 与检索番号同号, 零填充位数不限: ``muge0003`` / ``muge003`` / ``muge00003`` 都是 MUGE-003.

    ``exact_ids`` 只有五位与去填充两种写法, DMM 通贩的 cid 还有三位 / 四位的 (``muge0003``), 只比字符串会漏掉它, 租赁页反而成了「精确命中」."""
    bare = _strip_cid_prefix(content_id)
    if content_id in exact_ids or bare in exact_ids:
        return True
    keys = {(p.prefix, p.digits) for e in exact_ids if (p := parse_cid(e)) is not None and not p.suffix}
    return any(
        (p := parse_cid(cid)) is not None and not p.suffix and (p.prefix, p.digits) in keys
        for cid in (content_id, bare)
    )


def _format_edition(url: str) -> EditionKind | None:
    """详情页是蓝光 / 租赁商品 (内容与普通版相同, 封面带蓝框 / 日期是租赁的): 有普通版时不选它们. 地址在 ``/rental/`` 下、编号带 ``bod`` / 尾 ``r``."""
    match = re.search(r"(?:cid|id|content)=([^/&?]+)", url)
    return cid_format_kind(match.group(1).lower() if match else "", url)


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
#: 按文件时长挑片时最多看几个「商品家族」(cid 的店铺前缀, 如 ``33sksk`` / ``118sksk`` / ``337sksk``): 同一个番号被不同片商复用时,
#: 别的片商的商品常排在搜索结果很后面 (SKSK-003 的 118sksk003 排第 5 个以后), 只看前几个网址会漏掉 (fork).
_FAMILY_PROBE_LIMIT = 6
_CID_FAMILY = re.compile(r"^(?:h_\d+|\d+)?")


def _cid_family(content_id: str) -> str:
    """cid 的店铺前缀 (``33sksk00003`` 与 ``33sksk003`` 都是 ``33``, ``h_918bug023`` 是 ``h_918``, ``bug023`` 是空串): 同一前缀多半是同一部片的几个商品."""
    match = _CID_FAMILY.match(content_id.lower())
    return match.group(0) if match else ""


_SPLIT_CID_SUFFIX = re.compile(r"\d[a-z]+$")
"""厂商前缀去掉之后的 cid 在数字后带字母后缀 (`1sgki00010c` 一类的分割版 / 特别版商品): 按文件时长挑商品时排在后面.

必须先去掉厂商前缀再判: ``h_918bug023`` 的「8b」是前缀与片名的交界, 不是后缀."""


def _known_edition_suffix(number: str, content_id: str) -> bool:
    """同号商品、后缀是已知的特典版 (``v`` / ``sp``) 或单个字母 (分割版). ``ex`` (多半是内容相同的包装版, 要镜像才判得出) 与 ``tk`` 这类别的后缀不算: 版次兄弟页另有一套按镜像判的抓取."""
    suffix = cid_suffix(number, content_id)
    if cid_format_kind(content_id) is not None:
        return False  # 蓝光 / 租赁商品不是另一部片 (``118abp937r``, ``118abp00937bod``), 不当分割版候选
    return bool(suffix) and (
        suffix in (SPECIAL_SUFFIXES - {"ex"}) or (len(suffix or "") == 1 and (suffix or "").isalpha())
    )


def _is_split_cid(url: str) -> bool:
    """详情页地址 (``cid=`` / ``?id=`` 两种写法) 的 cid 是不是分割版 / 特别版."""
    match = re.search(r"(?:cid|id|content)=([^/&?]+)", url)
    return match is not None and _SPLIT_CID_SUFFIX.search(_strip_cid_prefix(match.group(1))) is not None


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


def _same_work(digital: MediaMetadata, mono: MediaMetadata) -> bool:
    """(fork) 比 ``_same_film`` 严: 标题相同, 再加发售日同一天或片长差 2 分钟以内. 给店铺前缀不同、没按片长判过的通販页用."""
    title = _norm_text(digital.title)
    if not title or title != _norm_text(mono.title):
        return False
    if mono.release and mono.release == digital.release:
        return True
    return mono.runtime is not None and digital.runtime is not None and abs(mono.runtime - digital.runtime) <= 2


def _is_reissue_page(url: str, page: MediaMetadata) -> bool:
    """这一页是廉价再发版: 标题带再发标记 (「【アウトレット】」「廉価版」…), 或编号本身不带后缀而封面图在带再版后缀的目录下 (``7gvg450`` 的图在 ``7gvg450so``)."""
    if marker_kind(page.title) is EditionKind.REISSUE:
        return True
    cid = DmmCrawler._url_content_id(url)
    if cid is None:
        return False
    if is_reissue_cid(cid):
        return True
    return any(
        (image := image_cid(t)) is not None and image != cid and is_reissue_cid(image) for t in page.thumb_urls[:2]
    )


def _dedupe(urls: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(urls))


def merge_digital_mono(digital: MediaMetadata, mono: MediaMetadata) -> MediaMetadata:
    """同号配信页与通販页合并为一条.

    实体发售日取通販页, 配信日取配信页, ``release`` 实体优先; 封面与海报通販的排前 (实体版的竖版 / 横版更贴近
    实物), 配信的接后兜底; 其余字段以配信为主, 配信缺的用通販补 (通販页没有预告片).
    """
    release_digital = digital.release_digital or digital.release
    # (fork) 再版商品 (``release_reissue``) 的日子是重新上架日, 不当实体日; 通販页没声明种类的 ``release`` 也不能拿来顶.
    release_physical = mono.release_physical or (None if mono.release_reissue else mono.release)
    return digital.model_copy(
        update={
            "release": release_physical or release_digital,
            "release_physical": release_physical,
            "release_digital": release_digital,
            "release_reissue": mono.release_reissue or digital.release_reissue,
            "thumb_urls": _dedupe([*mono.thumb_urls, *digital.thumb_urls]),
            "poster_urls": _dedupe([*mono.poster_urls, *digital.poster_urls]),
            "title": digital.title or mono.title,
            "actors": digital.actors or mono.actors,
            "studio": digital.studio or mono.studio,
            "publisher": digital.publisher or mono.publisher,
            "runtime": digital.runtime or mono.runtime,
            "tags": digital.tags or mono.tags,
            "series": digital.series or mono.series,
            # (fork) 系列 ID 跟着系列名走: 配信页没有系列时取通販页的
            "series_id": digital.series_id if digital.series else mono.series_id,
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
_REVIEW_COUNT_XPATH = "//p[contains(@class,'d-review__evaluates')]/strong/text()"  # (fork)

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


SERIES_STILL_GUESSES = 20
"""系列清单的配信作品没有剧照列表, 按 cid 推导前这么多张高清剧照网址; 图片缓存遇到第一张下不到的就停."""


def series_still_guesses(cid: str) -> list[str]:
    """配信 cid 的高清剧照网址 ``{cid}jp-N.jpg`` (N 从 1 起), 张数未知, 给图片缓存逐张试."""
    return [f"{PICS_CDN}/digital/video/{cid}/{cid}jp-{n}.jpg" for n in range(1, SERIES_STILL_GUESSES + 1)]


class _UndecidedPages(Exception):
    """(fork) 补找通販页时有几部不同的片都对得上又分不出: 本来源这次不写入 (与主路径挑片未定同一结果)."""


class DmmCrawler(Crawler):
    """``base_url`` 只决定检索页 (``/search/``) 与连通性探测的主机; GraphQL 接口与详情页主机取自检索结果与固定地址."""

    def __init__(
        self,
        client: HttpClient,
        config: SiteConfig | None = None,
        *,
        r18_db: R18Database | None = None,
        catalog_mono_cids: Callable[[str], Awaitable[list[str]]] | None = None,  # (fork)
    ):
        super().__init__(client, config)
        # (fork) 系列清单里 DMM 给的 DVD 商品编号 (按番号), 搜索查不到时直接开详情页
        self._catalog_mono_cids = catalog_mono_cids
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

    #: 自己的 ``fetch`` 里按文件时长在同号的几个商品家族之间挑 (``_pick_by_duration``).
    picks_by_file_evidence = True  # (fork)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = await self._search_urls(query)
        return urls[0] if urls else None

    @staticmethod
    def _exact_ids(number: str) -> frozenset[str]:
        """检索番号规范化后的 cid 两种形态 (五位零填充与去填充); 与 ``_search_urls`` 同一口径."""
        parts = split_cid_number(number)
        if parts is None:
            return frozenset()
        prefix, digits = parts
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]
        return frozenset({f"{prefix}{digits:0>5}", f"{prefix}{digits}"})

    @staticmethod
    def archive_urls(number: str) -> list[str]:
        """网页存档里按精确网址查快照用的详情页地址, 配信页在前 (cid 数字五位零填充), 通販 DVD 页在后 (三位).

        与 ``_exact_ids`` 同一口径拆番号 (去掉 >=5 位数字的前导 ``00``); DMM 当前已不提供的旧页只能靠 cid 形态猜地址.
        """
        parts = split_cid_number(number)
        if parts is None:
            return []
        prefix, digits = parts
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]
        # 补零写法 (SSIS-0834) 的真实 cid 是 ssis00834 / ssis834: 先去掉前导零再按各页的位数补.
        core = digits.lstrip("0") or "0"
        return [
            f"https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={prefix}{core:0>5}/",
            f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={prefix}{core:0>3}/",
        ]

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        with partial.collecting() as gaps:  # (fork) 没取到的页面记在结果上, 不当定论
            try:
                result = await self._fetch_pages(query, options)
            except _UndecidedPages:
                return None
        if result is not None:
            # 别的页已经给了演员时, 某一页的名单不全不影响结果
            marks = sorted(gaps - ({partial.CAST} if result.actors else set()))
            if marks:
                result = result.model_copy(update={"partial": marks})
        return result

    async def _fetch_pages(self, query: SearchQuery, options: FetchOptions | None) -> MediaMetadata | None:
        """配信页优先作主来源; 同号通販页存在时一并抓取合并, 实体发售日与实体封面优先.

        通販页只补充, 抓取失败不影响配信页结果. 邻号不合并: 通販页的 cid 去掉厂商前缀后必须与检索番号精确相等.
        """
        t0 = time.monotonic()
        # 本次抓取内同一网址只抓一次: 按 hint 逐页探过的页, 选不中时回到原规则也不重抓.
        cache: dict[str, MediaMetadata | None] = {}
        urls = await self._search_urls(query)
        from_mirror = not urls  # (fork)
        if from_mirror:
            urls = await self._mirror_mono_fallback(query, options, cache)
        if not urls:
            self.logger.info("search miss", number=query.number)
            return None
        exact_ids = self._exact_ids(query.number)
        urls = await self._regular_before_reissue(urls, exact_ids, options, cache)
        # (fork) 库里已核实的商品编号在候选里: 它就是主来源, 先于 hint / 片长挑页 (版次重选 ``resolve_edition`` 照旧)
        pinned = self._pinned_url(urls, query)
        dropped: list[str] = []  # (fork) 钉选时去掉的别的家族商品
        if pinned is not None:
            urls = [pinned, *(u for u in urls if u != pinned)]
            kept = self._only_pinned_family(pinned, urls, query.number, exact_ids)
            dropped, urls = [u for u in urls if u not in kept], kept
        strong_hint = query.hint if query.hint is not None and pinned is None else None
        picked = await self._pick_by_hint(urls, strong_hint, options, cache) if strong_hint is not None else None
        if picked is not None:
            # 同号有兄弟条目: 主来源是与 hint 吻合的那一页; 通販页逐个试到同一部片为止.
            assert strong_hint is not None
            hint = strong_hint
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
            partnered = self._mono_partner(primary, urls, exact_ids) is not None
            if (
                pinned is None
                and query.file_duration is not None
                and len(urls) > 1
                and (not partnered or len(self._same_number_families(urls, query.number, exact_ids)) > 1)
            ):
                # 知道文件时长: 同号的几个商品家族 (同一番号可能被不同片商复用) 各看一个, 加上原来的前几个候选 (分割版 / 特别版排后),
                # 按证据挑与文件吻合的那部; 抓过的页复用 ``cache``. 排在最前的配信页有同号通販页可合并时以前不挑,
                # SKSK-003 因此取了 AVS 2013 年的那部 (文件是 SUKESUKE 2019 年的 142 分版), 现在一样要挑 (fork).
                selection, same_film = await self._pick_by_duration(
                    urls, query, exact_ids, options, cache, per_family=partnered, all_same_number=from_mirror
                )
                if selection.ambiguous:
                    # 同号多部片, 片长 / 路径线索都分不出是哪一部: 不猜, 这一来源这次不写入, 交身份待审 (其余来源与兜底照常).
                    report_undecided("dmm", selection.candidates, query.file_duration)
                    self._note_partial("same number, several films, undecided", primary, None)
                    current().warning("dmm: same number undecided, not written", number=query.number, first=primary)
                    return None
                chosen = selection.key
                if chosen is not None and partnered and self._url_family(primary) in same_film:
                    # 排在最前的配信页本来就是这部片: 配信页优先作主来源, 只去掉别的片的商品.
                    urls = [u for u in urls if self._url_family(u) in same_film]
                elif chosen is not None:
                    if chosen != primary:
                        self.logger.info(
                            "primary chosen by file duration", url=chosen, first=primary, basis=selection.basis
                        )
                    primary = chosen
                    # 判为另一部片的商品家族 (以及没看过的家族) 不再参与合并 / 版次查询: 它们的数据不能进这部片 (fork).
                    urls = [chosen, *(u for u in urls if u != chosen and self._url_family(u) in same_film)]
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
                candidates = [primary] if pinned is not None else self._primary_candidates(primary, urls, exact_ids)
                fetched = await asyncio.gather(
                    *(self._scrape_cached(url, options, cache) for url in [*candidates, partner]),
                    return_exceptions=True,
                )
                partner_result = fetched[-1]
                primary_url, primary_result = self._pick_primary(candidates, fetched[:-1], partner_result)
                # 核对实体页后可能改选了另一个配信候选: 版次查询的锚点要跟着换, 否则会按排第一的别片去找特典版.
                primary = primary_url
                result = await self._physical_if_digital_differs(
                    query, primary_url, primary_result, partner, partner_result, options, cache
                )
                if result is None:
                    result = self._combine(primary_url, partner, primary_result, partner_result)
        if result is not None and dropped and result.release_physical is None:  # (fork)
            result = await self._other_family_mono(result, primary, dropped, exact_ids, options, cache)
        if result is not None and query.file_duration is not None:
            # 选中的商品片长与文件对不上: 同一部片的特典版 / 分割版另有 cid, 改用片长吻合的那个 (Q157; 流程见 ``dmm_editions``).
            primary, result = await resolve_edition(query, primary, urls, result, self._edition_hooks(options, cache))
        if (
            result is not None and self.config is not None and self.config.merge_variant_stills
        ):  # (fork) 上游 PR #921: 分卷剧照
            variants = variant_urls(
                primary, urls, self._url_content_id, lambda u: _parse_category(u) is Category.DIGITAL
            )
            result = await merge_variant_stills(
                result, variants, lambda u: self._scrape_cached(u, options, cache), self.logger
            )
        result = self._align_number(result, query.number)
        elapsed = round(time.monotonic() - t0, 2)
        if result is None:
            # (fork, Q492) 走到这里是页面取到了但没解析出内容; 查无与请求失败另有记录
            self.logger.warning(
                "scrape failed",
                number=query.number,
                url=primary,
                duration_s=elapsed,
                reason="detail page yielded nothing",
            )
        else:
            self.logger.info("scrape ok", number=query.number, title=result.title, duration_s=elapsed)
        return result

    def _only_pinned_family(self, pinned: str, urls: list[str], number: str, exact_ids: frozenset[str]) -> list[str]:
        """(fork) 同号有几个商品家族 (同一番号可能被不同片商复用) 时, 钉选页之外只留它自己家族的同号商品.

        钉选跳过了按片长挑片, 别的家族没按证据判过是不是同一部片, 不能拿来合并通販页 / 补图 (与 ``_pick_by_duration`` 选中后
        去掉别的片的家族同理). 只有一个家族时不动."""
        same_number = set(self._same_number_urls(urls, number, exact_ids))
        if len({self._url_family(u) for u in same_number}) < 2:
            return urls
        family = self._url_family(pinned)
        dropped = [u for u in urls if u in same_number and self._url_family(u) != family]
        if dropped:
            self.logger.info("pinned page keeps only its own product family", number=number, dropped=len(dropped))
        return [u for u in urls if u not in dropped]

    async def _other_family_mono(
        self,
        result: MediaMetadata,
        primary: str,
        dropped: Sequence[str],
        exact_ids: frozenset[str],
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> MediaMetadata:
        """(fork) 同一部作品的通販页店铺前缀可能与配信页不同 (``61mdtm00012`` / ``84mdtm012``): 钉选去掉了别的家族后自己家族没有
        实体版时, 只有标题一字不差、且发售日同一天 (或片长几乎相同) 的同号通販页才合并回来; 其余仍不碰."""
        if _parse_category(primary) not in _MERGEABLE_PRIMARY:
            return result
        for url in self._mono_partners(primary, dropped, exact_ids):
            try:
                mono = await self._scrape_cached(url, options, cache)
            except Exception as error:
                self._note_partial("mono page failed, digital only", url, error)
                continue
            if mono is not None and _same_work(result, mono):
                self.logger.info("physical page of another store prefix merged", url=url)
                return merge_digital_mono(result, mono)
        return result

    def _pinned_url(self, urls: Sequence[str], query: SearchQuery) -> str | None:
        """(fork) ``query.preferred_ids`` 里库里已核实的商品 (cid 相同、配信 / 通販相同) 对应的候选地址; 候选里没有 (回落到原选法, 记 debug) 或没有偏好为 ``None``.

        钉住时本来会按 hint / 文件片长挑页的, 记一条 info 写明跳过了哪一步 (这些挑页要多抓页面, 这里不重算它会选谁)."""
        wanted = preferred_for(query, SiteName.DMM.value)
        if wanted is None:
            return None
        if is_physical_page(
            wanted
        ):  # 钉在通販页上会让配信页再也合并不进来 (配信页可能只是当时请求失败): 照常选页、照常合并
            self.logger.debug("preferred page is a physical page, not pinned", number=query.number)
            return None
        pinned = next((url for url in urls if same_product(url, wanted)), None)
        if pinned is None:
            self.logger.debug(
                "preferred content_id not among candidates", number=query.number, content_id=cid_of(wanted)
            )
            return None
        skipped = []
        if query.hint is not None and len(urls) > 1:
            skipped.append("hint_pick")
        if query.file_duration is not None and len(urls) > 1:
            skipped.append("duration_pick")
        if skipped or pinned != urls[0]:
            self.logger.info(
                "verified content_id pinned the primary page",
                number=query.number,
                content_id=cid_of(wanted),
                skipped=skipped,
                search_first=self._url_content_id(urls[0]),
                search_first_differs=pinned != urls[0],
            )
        return pinned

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
            found = await self._find_mono_page(query, file_duration, options, cache)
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
        query: SearchQuery,
        file_duration: FileDuration,
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> tuple[str, MediaMetadata, bool] | None:
        """检索结果里没有实体版时找通販页: r18 镜像按 dvd_id 对应的 cid (厂牌前缀推不出来的也能找到) 与按番号推导的一个 cid (Q105).

        (fork) 镜像给的候选都取回 (都对不上才试推导的), 按 ``select_by_evidence`` 挑 (与主路径同一套): 返回片长与文件吻合的那部的 (网址, 页面, 是否推导所得);
        没有吻合的返回 None; 几部不同的片里有吻合的但分不出哪一部时报未定 (``_UndecidedPages``)."""
        number = query.number
        candidates = [(_mono_url(cid), False) for cid in await self._r18_mono_cids(number)]  # (fork)
        derived_url = self._physical_url(number)
        if derived_url is not None and all(url != derived_url for url, _ in candidates):
            candidates.append((derived_url, True))
        path_text = path_segments(query.file_path, _norm_text)
        found: dict[str, tuple[MediaMetadata, bool]] = {}
        cands: list[Candidate] = []
        for url, derived in candidates:
            if derived and any(file_duration.matches(c.runtime) is True for c in cands):
                break  # 推导的 cid 是猜的, 只在镜像给的页都对不上时才试
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                if not partial.is_absent(exc):
                    task_issues.warn("取 DMM 通販页", url, exc)
                self.logger.warning("mono page failed", url=url, derived=derived, error=str(exc))
                partial.missed(partial.EDITION, exc)
                continue
            if isinstance(page, MediaMetadata):
                found[url] = (page, derived)
                cands.append(self._page_candidate(url, page, query, path_text))
        selection = select_by_evidence(cands, file_duration, decisive=bool(query.hint and query.hint.decisive))
        if selection.ambiguous and any(file_duration.matches(c.runtime) is True for c in cands):
            report_undecided("dmm", selection.candidates, file_duration)
            self.logger.warning("same number mono pages, undecided", number=number)
            current().warning("dmm: same number undecided, not written", number=number)
            raise _UndecidedPages
        chosen = found.get(selection.key or "")
        if selection.key is None or chosen is None or file_duration.matches(chosen[0].runtime) is not True:
            return None
        return selection.key, chosen[0], chosen[1]

    async def _mirror_mono_fallback(
        self, query: SearchQuery, options: FetchOptions | None, cache: dict[str, MediaMetadata | None]
    ) -> list[str]:
        """(fork) 检索没有结果时按系列清单给的 DVD 商品编号和 r18 镜像的 dvd_id 对应关系直接打开通販页:
        老片 (店铺前缀 cid, 如 ``24qbd001``) 的通販页常检索不到、详情页还在. 清单的编号是 DMM 自己给的, 排在前面.

        没有文件片长时至多试 ``SiteConfig.search_miss_cid_probes`` 个 cid, 取第一个打得开的; 有片长时候选 (清单的编号与镜像给的几个)
        都取回, 交给主路径按证据挑. 页面留在 ``cache`` 里不重抓; 都取不到返回空列表 (仍算检索未命中).
        """
        number = query.number
        _MIRROR_ERROR.set(None)  # (fork)
        cids = list(dict.fromkeys([*await self._listed_mono_cids(number), *await self._r18_mono_cids(number)]))
        if query.file_duration is None:
            cids = cids[: self.config.search_miss_cid_probes if self.config is not None else _MIRROR_MONO_PROBES]
        urls: list[str] = []
        for cid in cids:
            url = _mono_url(cid)
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.info("mirror mono page unavailable", number=number, url=url, error=str(exc))
                record_direct_page(url, f"按编号直接开通販页 cid={cid}", exc)  # (fork)
                if query.file_duration is not None:
                    partial.missed(partial.EDITION, exc)
                continue
            if isinstance(page, MediaMetadata) and page.title:
                self.logger.info("search miss, mono page from r18 mirror", number=number, url=url)
                record_direct_page(url, f"按编号直接开通販页 cid={cid}: 取到")  # (fork)
                urls.append(url)
                if query.file_duration is None:
                    break
            else:
                record_direct_page(url, f"按编号直接开通販页 cid={cid}: 页面打开了, 没有作品资料")  # (fork)
        if urls:
            keep_search_pages()  # (fork) 取到时检索页也随快照留存
        elif (error := _MIRROR_ERROR.get()) is not None:
            raise error  # (fork) 检索没有结果、镜像又读不出: 是没取到, 不能记成「没有这部片」
        return urls

    async def _listed_mono_cids(self, number: str) -> list[str]:
        """(fork) 系列清单里这个番号的通販 cid; 没接清单或查询失败返回空列表 (只记日志, 不影响刮削)."""
        if self._catalog_mono_cids is None:
            return []
        try:
            return await self._catalog_mono_cids(number)
        except Exception as exc:
            task_issues.warn("从系列清单查 DMM 通販编号", number, exc)
            self.logger.warning("catalog mono lookup failed", number=number, error=str(exc))
            partial.missed(partial.EDITION)
            return []

    async def _r18_mono_cids(self, number: str) -> list[str]:
        """r18 镜像里这个番号的通販 cid; 镜像未配置或查询失败返回空列表 (记任务警告, 结果标 ``partial``).

        (fork) 查询失败另记进 ``_MIRROR_ERROR``: 除镜像外没有别的候选时不能当「没有」."""
        if self._r18_db is None:
            return []
        try:
            async with self._r18_db.session() as session:
                return await R18Repository(session).find_mono_content_ids(number)
        except Exception as exc:
            _MIRROR_ERROR.set(report_read_failure("从 r18 查 DMM 通販编号", number, exc))  # (fork)
            self.logger.warning("r18 mono lookup failed", number=number, error=str(exc))
            partial.missed(partial.EDITION)
            return []

    @staticmethod
    def _physical_url(number: str) -> str | None:
        """番号 → 通販页 cid 推导 (``1`` + 小写前缀 + 至少 3 位数字, 如 MOON-003 → 1moon003); 番号拆不出前缀与数字时没有."""
        parts = split_cid_number(number)
        if parts is None:
            return None
        prefix, digits = parts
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
            if content_id is not None and (
                self._strip_store_prefix(content_id) in exact_ids or _same_number_cid(content_id, exact_ids)
            ):
                out.append(url)
            if len(out) == _MAX_PRIMARY_CANDIDATES:
                break
        return out

    async def _pick_by_duration(
        self,
        urls: Sequence[str],
        query: SearchQuery,
        exact_ids: frozenset[str],
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
        *,
        per_family: bool = False,
        all_same_number: bool = False,
    ) -> tuple[Selection, frozenset[str]]:
        """前 ``_DURATION_PROBE_LIMIT`` 个与检索番号同号的候选 (厂牌前缀的 cid 也算), 加上其余每个商品家族的第一个 (至多
        ``_FAMILY_PROBE_LIMIT`` 个家族), 里按证据挑与文件吻合的那部; 第二项是与选中者是同一部片的商品家族 (选中者自己的家族在内).

        规则见 ``crawlers.same_number.select_by_evidence``: 片长在容差内只有一部就选它; 有多部不同的片时看片长是否分得开、
        文件路径线索、条目线索 (只作旁证, 须与片长互相印证); 都挑不出返回未定. 没有任何一部吻合 (或都抓不到) 返回空选择, 调用方照原排序.
        分割版 / 特别版 cid (同号、数字后带字母后缀的商品, 如 ``1sdde00733v``) 也是候选, 排在后面 (与 ``_selection_key`` 同口径: 带后缀的
        不算「番号完全相等」, 但不被排除); 抓到的页复用 ``cache``.
        """
        assert query.file_duration is not None
        # (fork) 按镜像 dvd_id 对应打开的页 (``all_same_number``) 本来就是这个番号的商品, cid 写法对不上番号也算.
        same_number = list(urls) if all_same_number else self._same_number_urls(urls, query.number, exact_ids)
        # 排在最前的配信页另有同号通販页可合并时 (``per_family``), 同一家族的商品交给合并与版次查询, 这里每个家族只看第一个.
        head = [] if per_family else same_number[:_DURATION_PROBE_LIMIT]
        families = {self._url_family(u) for u in head}
        for url in same_number[len(head) :]:
            family = self._url_family(url)
            if family not in families and len(families) < _FAMILY_PROBE_LIMIT and not _is_split_cid(url):
                families.add(family)
                head.append(url)
        ordered = [u for u in head if not _is_split_cid(u)] + [u for u in head if _is_split_cid(u)]
        path_text = path_segments(query.file_path, _norm_text)
        cands: list[Candidate] = []
        for url in ordered:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                self.logger.warning("duration probe page failed, skipped", url=url, error=str(exc))
                partial.missed(partial.EDITION, exc)
                continue
            if page is not None:
                cands.append(self._page_candidate(url, page, query, path_text))
        selection = select_by_evidence(cands, query.file_duration, decisive=bool(query.hint and query.hint.decisive))
        chosen = next((c for c in cands if c.key == selection.key), None)
        if chosen is None:
            return selection, frozenset(self._url_family(u) for u in urls)
        same_film = {self._url_family(c.key) for c in cands if not is_distinct(chosen, c)}
        # 一个家族里有一个商品被判为另一部片, 整个家族都不算 (同店铺前缀的配信 / 通販是同一部片的两个商品).
        same_film -= {self._url_family(c.key) for c in cands if is_distinct(chosen, c)}
        return selection, frozenset(same_film | {self._url_family(chosen.key)})

    def _page_candidate(
        self, url: str, page: MediaMetadata, query: SearchQuery, path_text: tuple[str, ...]
    ) -> Candidate:
        """(fork) 详情页 -> ``select_by_evidence`` 的候选: 挑页的几处共用."""
        years = release_years(page)
        return Candidate(
            key=url,
            detail=(
                f"{self._url_content_id(url)} / {page.studio or '-'} / {page.release or '-'} / "
                f"{page.runtime or '-'} 分 / {page.title or '-'}"
            ),
            runtime=page.runtime,
            maker=_norm_text(page.studio),
            year=min(years) if years else None,
            path_clue=path_clue(page, path_text, _norm_text),
            hint_match=hint_supports(page, query.hint),
            year_clue=year_clue(years, query.file_path),
        )

    def _same_number_urls(self, urls: Sequence[str], number: str, exact_ids: frozenset[str]) -> list[str]:
        """与检索番号同号的候选 (厂牌前缀的 cid、已知的特典 / 分割后缀也算), 保持排序."""
        return [
            u
            for u in urls
            if (cid := self._url_content_id(u)) is not None
            and (_same_number_cid(cid, exact_ids) or _known_edition_suffix(number, cid))
        ]

    def _same_number_families(self, urls: Sequence[str], number: str, exact_ids: frozenset[str]) -> set[str]:
        return {self._url_family(u) for u in self._same_number_urls(urls, number, exact_ids)}

    def _url_family(self, url: str) -> str:
        cid = self._url_content_id(url)
        return _cid_family(cid) if cid is not None else url

    def _edition_hooks(self, options: FetchOptions | None, cache: dict[str, MediaMetadata | None]) -> EditionHooks:
        def service_of(url: str) -> str | None:
            category = _parse_category(url)
            if category in _MERGEABLE_PRIMARY:
                return "digital"
            return "mono" if category is Category.MONO else None

        def merge(digital: MediaMetadata, mono: MediaMetadata) -> MediaMetadata | None:
            return merge_digital_mono(digital, mono) if _same_film(digital, mono) else None

        return EditionHooks(
            scrape=lambda url: self._scrape_cached(url, options, cache),
            service_of=service_of,
            merge=merge,
            mono_url=_mono_url,
            r18_db=self._r18_db,
            logger=self.logger,
        )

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
        key = self._cache_key(url)
        if key not in cache:
            with capture_detail():
                cache[key] = await self._scrape(url, options)
        return cache[key]

    @staticmethod
    def _cache_key(url: str) -> str:
        """缓存键: 柜台 + cid. 搜索结果里的网址带 ``&i3_ref`` 等参数, 自拼的网址没有, 按原网址记会把同一页抓两遍."""
        cid = DmmCrawler._url_content_id(url)
        return url if cid is None else f"{_parse_category(url).name}:{cid}"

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
                partial.missed(partial.EDITION, exc)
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
        if partner_usable is None:  # (fork)
            self._note_partial(
                "mono page failed, digital only", partner_url, partner if isinstance(partner, BaseException) else None
            )
            return primary
        if not _same_film(primary, partner_usable):
            self._note_partial("mono page is not the same film, digital only", partner_url, None)
            return primary
        return merge_digital_mono(primary, partner_usable)

    def _note_partial(self, message: str, url: str, error: BaseException | None) -> None:
        if error is not None:
            partial.missed(partial.EDITION, error)
        detail = str(error) if error is not None else ""
        self.logger.warning(message, url=url, error=detail)
        current().warning(f"dmm: {message}", url=url, error=detail)

    async def _regular_before_reissue(
        self,
        urls: list[str],
        exact_ids: frozenset[str],
        options: FetchOptions | None,
        cache: dict[str, MediaMetadata | None],
    ) -> list[str]:
        """同号的通販页有两个以上时, 廉价再发版 (标题带「アウトレット」等, 或封面图在 ``…so`` 目录下) 排到同一部片的普通页后面.

        两个商品 (``13gvg450`` 与 ``7gvg450``) 的编号去掉前缀数字后都与番号相等, 原来的选择键分不出, 靠网址字典序碰巧取了廉价版
        (封面上带「特別価格」价格贴纸). 只在同柜台有多个精确同号候选时才多抓页 (抓过的页复用 ``cache``); 页抓不到就保持原顺序.
        """
        same = [
            u
            for u in urls[:_DURATION_PROBE_LIMIT]
            if _parse_category(u) is Category.MONO
            and (cid := self._url_content_id(u)) is not None
            and _same_number_cid(cid, exact_ids)
            and _format_edition(u) is None
        ]
        if len(same) < 2:
            return urls
        pages: dict[str, MediaMetadata] = {}
        for url in same:
            try:
                page = await self._scrape_cached(url, options, cache)
            except Exception as exc:
                task_issues.warn("核对再发版 (顺序保持原样)", url, exc)
                self.logger.warning("reissue probe page failed, order kept", url=url, error=str(exc))
                partial.missed(partial.EDITION, exc)
                return urls
            if page is not None:
                pages[url] = page
        regular = [u for u in same if u in pages and not _is_reissue_page(u, pages[u])]
        reissue = [u for u in same if u in pages and _is_reissue_page(u, pages[u])]
        if not regular or not reissue:
            return urls
        # 只把「与某个普通页是同一部片」的廉价版后移 (同号另一部片的页不动)
        moved = [u for u in reissue if any(_same_film(pages[r], pages[u]) for r in regular)]
        if not moved:
            return urls
        self.logger.info("reissue pages after regular ones", moved=[self._url_content_id(u) for u in moved])
        return [u for u in urls if u not in moved] + [u for u in urls if u in moved]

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
            if content_id is not None and (
                self._strip_store_prefix(content_id) in exact_ids or _same_number_cid(content_id, exact_ids)
            ):
                matches.append(url)
        # 普通版优先于 d\d+ 前缀的限定版; 同类保持搜索排序.
        matches.sort(key=lambda url: 1 if re.match(r"d\d+", self._url_content_id(url) or "") else 0)
        return matches

    async def _search_urls(self, query: SearchQuery) -> list[str]:
        """按选择键从高到低排序的全部同号候选详情地址."""
        number = query.number
        # 拆出前缀与数字 (前缀自带的数字算前缀).
        parts = split_cid_number(number)
        if parts is None:
            return []
        prefix, digits = parts

        # 数字 >=5 位且以 00 开头时去掉前导 00 (DMM cid 填充).
        if len(digits) >= 5 and digits.startswith("00"):
            digits = digits[2:]

        # 搜索变体: 五位零填充与去填充.
        number_00 = f"{prefix}{digits:0>5}"
        number_no_00 = f"{prefix}{digits}"

        search_urls = [
            f"{self.base_url}/search/=/searchstr={number_00}/sort=ranking/",  # (fork)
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
            return []  # (fork)

        # 选择键依次为分类优先级、与规范化检索番号完全相等、URL 字典序, 末位键消除 set 迭代顺序的影响.
        exact_ids = frozenset({number_00, number_no_00})
        return sorted(all_urls, key=lambda u: self._selection_key(u, exact_ids), reverse=True)  # (fork)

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
            if (  # (fork)
                re.search(rf"[^a-z]{re.escape(n_padded)}[^0-9]", url)
                or re.search(rf"[^a-z]{re.escape(n_short)}[^0-9]", url)
                # 通販 cid 的零填充不止五位 / 去填充两种 (``muge0003``): 数字前允许任意个 0.
                or re.search(rf"[^a-z]{re.escape(prefix)}0*{re.escape(digits.lstrip('0') or '0')}[^0-9]", url)
            ):
                results.append(url)

        return results

    @staticmethod
    def _selection_key(url: str, exact_ids: frozenset[str]) -> tuple[int, int, int, str]:
        """候选选择键, 值大者优先: 番号完全相等的普通版 > 不是蓝光 / 租赁商品 > 分类优先级 > URL 字典序 ((fork) 原先分类在前: 带 ``so`` / ``dod`` 后缀的通販再版
        会压过配信的普通版, 取到再版日与再版封面). 蓝光 / 租赁商品 (``118abp00937bod``, ``/rental/`` 页) 内容与普通版相同但封面带蓝框,
        同号有通常版 (DVD / 配信) 时排在它们后面.

        ``exact_ids`` 为检索番号的零填充与去填充两种形态. 详情 URL 的内容标识原样或去掉站点前缀后
        与之相等时, 优先于 ``sora00652a`` / ``118abp313dod`` 一类带后缀变体. 末位键保证同优先级
        同精确度下仍有确定结果.
        """
        priority = _CATEGORY_PRIORITY.get(_parse_category(url), 0)
        content_id = DmmCrawler._url_content_id(url)
        exact = 1 if content_id is not None and _same_number_cid(content_id, exact_ids) else 0  # (fork)
        return (exact, 0 if _format_edition(url) is not None else 1, priority, url)

    @staticmethod
    def _url_content_id(url: str) -> str | None:
        """从详情 URL 提取内容标识并转小写; 取 cid / id / content 查询参数."""
        match = re.search(r"(?:cid|id|content)=([^/&?]+)", url)
        return match.group(1).lower() if match else None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        result = await self._scrape_page(url, options)
        return self._label_suffix_edition(result, url)

    @staticmethod
    def _label_suffix_edition(result: MediaMetadata | None, url: str) -> MediaMetadata | None:
        """(fork) 选中的商品编号带版次后缀 / 是蓝光、租赁商品 (只剩它们时): 按后缀、页面种类、标题标上对应的版次 (已按文件片长标过的不动)."""
        if result is None or result.edition is not None:
            return result
        cid = DmmCrawler._url_content_id(url)
        kind = cid_edition_kind(cid) if cid else None
        if cid is not None and kind is None:
            # 蓝光 / 租赁商品: 租赁页 (``/rental/``)、标题带「（ブルーレイディスク）」也算 (``6snis166`` 没有后缀).
            kind = cid_format_kind(cid, url)
            if kind in (None, EditionKind.RENTAL) and marker_kind(result.title) is EditionKind.BLURAY:
                kind = EditionKind.BLURAY  # 蓝光的租赁页 (SNIS-166) 按蓝光算: 封面带蓝框
        if cid is None or kind is None:
            return result
        return result.model_copy(
            update={
                "edition": EditionRef(
                    kind=kind, product_id=cid, runtime=result.runtime, basis=EditionBasis.MIRROR_SIBLING
                )
            }
        )

    async def _scrape_page(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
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
        release = _dmm_release_date(data.deliveryStartDate)  # (fork)

        return MediaMetadata(
            number=number,
            title=data.title or None,
            actors=film_actors_with_ids((a.name, a.id) for a in data.actresses if a.name),  # (fork)
            studio=data.maker.name if data.maker else None,
            publisher=data.label.name if data.label else None,
            release=release,  # (fork)
            release_digital=release,
            runtime=runtime,
            tags=[g.name for g in data.genres if g.name],
            series=data.series.name if data.series else None,
            series_id=data.series.id if data.series else None,  # (fork)
            plot=data.description or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            trailer_urls=trailer_urls,
            score=resp.data.reviewSummary.average if resp.data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=resp.data.reviewSummary.total if resp.data.reviewSummary else None,  # (fork)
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
        digital_raw = extract_text(  # (fork)
            html,
            f"{_multi}//dt[contains(text(),'配信開始日')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'配信開始日')]/{_dd_span}",
            "//td[contains(text(),'配信開始日')]/following-sibling::td/text()",  # (fork)
        )
        sale_raw = extract_text(
            html,
            f"{_multi}//dt[contains(text(),'発売日')]/{_dd_span}",
            f"{_single}//dt[contains(text(),'発売日')]/{_dd_span}",
            "//td[contains(text(),'発売日')]/following-sibling::td/text()",
            "//th[contains(text(),'発売日')]/following-sibling::td/text()",
        )
        digital = self._parse_release(digital_raw)  # (fork)
        sale = self._parse_release(sale_raw)
        release_reissue: str | None = None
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
        cast_missing = False  # (fork)
        performer_url = _performer_fragment_url(html, url, number_raw)
        if performer_url is not None:
            try:
                full = _performer_fragment_names(await self.client.get_html(performer_url, cookies=cookies))
            except (RequestError, SourceError) as error:
                # (fork) 页面直接列出的只是一部分, 不当完整名单写: 本次不给演员, 库里已有的完整名单由引擎保留, 之后补抓.
                self.logger.warning("performer list fetch failed", url=performer_url, error=str(error))
                if not partial.is_absent(error):
                    partial.missed(partial.CAST, error)
                    actors, cast_missing = [], True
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

        # (fork) 通販商品的 cid 带 so / dod 等后缀只是线索, 单凭它不判再版 (nsps675so 与各站同日): 页上的「発売日」比同页的配信开始日晚
        # 一年以上才是重新上架日, 另存 ``release_reissue``, 不进实体发售日 (GVG-268: 原版 2016-02-18, 抓到的 2018-10-18).
        # 抓取时看不到别的站, 站间的日期证据留给聚合 (``aggregate/release_dates``).
        shown_cid = image_cid(cover_url) if cover_url else None
        if (
            release_physical
            and (is_reissue_cid(number_raw) or (shown_cid is not None and is_reissue_cid(shown_cid)))
            and late_enough_for_reissue(parse_day(release_physical), [parse_day(digital)])
        ):
            release_reissue, release_physical = release_physical, None
            release = release_digital

        extrafanart = _extrafanart_urls(html)

        plot = "\n".join(extract_all_texts(html, CSSSelector(".wrapper-detailContents~div>p.mg-b20::text")))

        score_text = extract_text(
            html,
            "//p[contains(@class,'d-review__average')]/strong/text()",
            '//script[@type="application/ld+json"]/text()',
        )
        score = self._parse_score(score_text)
        score_count = self._parse_count(extract_text(html, _REVIEW_COUNT_XPATH))  # (fork)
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
            partial=[partial.CAST] if cast_missing else [],  # (fork)
            studio=studio or None,
            publisher=publisher or None,
            release=release,
            release_physical=release_physical,  # (fork)
            release_digital=release_digital,
            release_reissue=release_reissue,
            runtime=runtime,
            tags=tags,
            series=series or None,
            series_id=dmm_mono_series.detail_series_id(html) if series else None,  # (fork)
            plot=plot or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            score=score,
            score_max=_SCORE_MAX,
            score_count=score_count,  # (fork)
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
        actors = drop_ui_labels(actors)  # (fork)
        tags = extract_all_texts(html, "//td[contains(text(),'ジャンル')]/following-sibling::td/a/text()")

        # 页面只引用标准 CDN, 高清副本由 dmm_cdn 推导; 竖版海报取 ps 形态.
        cover_url = extract_text(html, '//meta[@property="og:image"]/@content').replace("ps.jpg", "pl.jpg")
        thumb_urls = image_candidates(cover_url) if cover_url else []
        poster_urls = poster_candidates(cover_url)

        extrafanart = _extrafanart_urls(html)
        plot = extract_text(html, CSSSelector(".clear p::text"))
        score_text = extract_text(html, "//p[contains(@class,'d-review__average')]/strong/text()")
        score = self._parse_score(score_text)
        score_count = self._parse_count(extract_text(html, _REVIEW_COUNT_XPATH))  # (fork)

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
            series_id=dmm_mono_series.detail_series_id(html) if series else None,  # (fork)
            plot=plot or None,
            thumb_urls=thumb_urls,
            poster_urls=poster_urls,
            score=score,
            score_max=_SCORE_MAX,
            score_count=score_count,  # (fork)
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

        release = _dmm_release_date(data.startDeliveryAt)  # (fork)
        sample_movie = data.sampleMovie
        trailer_urls = self._derive_fanza_trailers(sample_movie.url) if sample_movie else []  # (fork)

        play_info = data.playInfo
        runtime = int(play_info.duration / 60) if play_info and play_info.duration else None

        extrafanart = [sp.imageLarge for sp in data.samplePictures if sp.imageLarge]

        return MediaMetadata(
            number=cid,
            title=data.title,
            actors=film_actors(a.name for a in data.actresses if a.name),
            studio=data.maker.name if data.maker else None,
            publisher=data.label.name if data.label else None,
            release=release,  # (fork)
            release_digital=release,
            runtime=runtime,
            tags=[g.name for g in data.genres if g.name],
            series=data.series.name if data.series else None,
            plot=data.description or None,
            poster_urls=[data.packageImage] if data.packageImage else [],
            thumb_urls=[data.packageLargeImage] if data.packageLargeImage else [],
            trailer_urls=trailer_urls,  # (fork)
            score=data.reviewSummary.averagePoint if data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=data.reviewSummary.reviewerCount if data.reviewSummary else None,  # (fork)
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

        release = _dmm_release_date(data.startPublicAt)  # (fork)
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
            release=release,  # (fork)
            release_digital=release,
            runtime=None,
            tags=[g.name for g in data.genres if g.name],
            plot=data.description or None,
            poster_urls=[data.keyVisualImage] if data.keyVisualImage else [],
            thumb_urls=[data.packageImage] if data.packageImage else [],
            score=data.reviewSummary.averagePoint if data.reviewSummary else None,
            score_max=_SCORE_MAX,
            score_count=data.reviewSummary.reviewerCount if data.reviewSummary else None,  # (fork)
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
                        still_sets=[series_still_guesses(content.id)],
                    )
                )
            offset += SERIES_PAGE_SIZE
            if not page.result.contents or offset >= page.result.pageInfo.totalCount:
                return works

    async def mono_series_works(self, series_id: str) -> list[SeriesWork]:
        """(fork) 通販柜台系列一览里的全部商品, 按页翻到声明的总数; 同号的 DVD 行排在蓝光 / 按需刻录行前面 (调用方按番号合并时以它为准).

        请求失败抛 ``SourceError``; ``NOT_FOUND`` 只表示系列页本身已不存在 (第一页 404).
        """
        items: list[dmm_mono_series.MonoSeriesItem] = []
        for page_no in range(1, dmm_mono_series.MONO_SERIES_MAX_PAGES + 1):
            try:
                text = await self.client.get_html(
                    dmm_mono_series.mono_series_url(series_id, page_no), cookies=self.cookies
                )
            except SourceError as e:
                if page_no > 1 and e.reason is FailureReason.NOT_FOUND:
                    break  # 最后一页恰好排满, 页面又没有声明总数: 下一页不存在
                raise
            page = dmm_mono_series.parse_series_page(text)
            items.extend(page.items)
            if not page.items or len(page.items) < dmm_mono_series.MONO_SERIES_PAGE_SIZE:
                break
            if page.total is not None and len(items) >= page.total:
                break
        else:  # (fork) 到了翻页上限, 记下来没取全
            limit = dmm_mono_series.MONO_SERIES_MAX_PAGES
            self.logger.warning("mono series truncated", series_id=series_id, max_pages=limit, total=page.total)
            task_issues.warn("取 DMM 通販系列一览", series_id, f"到了翻页上限 {limit} 页, 只取了前 {len(items)} 个商品")
        items.sort(key=lambda item: item.format_variant)
        return [
            SeriesWork(
                number=self._cid_to_number(item.content_id, retail=True),
                content_id=item.content_id,
                title=item.title,
                cover_url=item.cover_url,
                actors=item.actors,
            )
            for item in items
        ]

    async def mono_series_of(self, content_id: str) -> SeriesRef | None:
        """(fork) 通販商品页上的系列; 商品不存在 (404) 或没有系列返回 None, 其余请求失败抛 ``SourceError``."""
        try:
            text = await self.client.get_html(dmm_mono_series.mono_detail_url(content_id), cookies=self.cookies)
        except SourceError as e:
            if e.reason is FailureReason.NOT_FOUND:
                return None
            raise
        return dmm_mono_series.detail_series(text)

    @staticmethod
    def _strip_store_prefix(cid: str) -> str:
        """去掉通販 / レンタル cid 在番号前多出的厂商代码与限定版标记 (118abf295 / d2gvh891).

        去掉后不是字母开头时保持原样: 数字开头的番号只出现在配信柜台 (13dsvr01968), 不走这里.
        """
        cleaned = re.sub(r"^(?:d\d+|\d+)", "", cid)
        return cleaned if cleaned[:1].isalpha() else cid

    @staticmethod  # (fork)
    def _align_number(result: MediaMetadata | None, number: str) -> MediaMetadata | None:
        """通販 cid 推不出前缀里的数字 (``t2800595`` 无从知道是 T28-595); 候选页已按检索番号的 cid 形态筛过, 拼起来的 cid 与检索番号一致而前缀拆法不同时
        直接用检索时的番号."""
        if result is None:
            return None
        asked, got = split_cid_number(number), split_cid_number(result.number)
        if asked is None or got is None:
            return result
        # 只有页面番号拼起来是 检索前缀 + 数字 (t28 + 005 与 t + 28005), 且编号相等, 才是同一部片被拆错了前缀; 不去前导零, 别的差异原样保留.
        joined = got[0] + got[1]
        rest = joined[len(asked[0]) :]
        if got[0] == asked[0] or not joined.startswith(asked[0]) or not rest.isdigit() or int(rest) != int(asked[1]):
            return result
        return result.model_copy(update={"number": f"{asked[0].upper()}-{asked[1]}"})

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

        if not retail:  # (fork)
            # 配信: 数字段超过 5 位时前面的数字并进前缀 (t2800595 → T28-595), 编号去补零.
            parts = split_digital_cid(cleaned)
            if parts is None:
                return cid.upper()
            prefix, digits = parts
            return f"{prefix.upper()}-{digits.lstrip('0') or '0'}"
        match = re.match(r"(\d*[a-z]+)(0*)(\d+)", cleaned)
        if not match:
            return cid.upper()
        prefix, zeros, digits = match.groups()
        return f"{prefix.upper()}-{zeros + digits}"  # (fork)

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

    @staticmethod  # (fork)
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
    def _derive_fanza_trailers(hls_url: str) -> list[str]:
        # HLS playlist → litevideo 直链 MP4: 换路径并把 playlist.m3u8 换成 {cid}_{档}_w.mp4.
        # (fork) 接口不说有哪几档: 从高到低全列出, 下载时按序尝试, 命中即停.
        if not hls_url:
            return []
        mp4_url = hls_url.replace("hlsvideo", "litevideo")
        cid_match = re.search(r"/([^/]+)/playlist\.m3u8", mp4_url)
        if not cid_match:
            return []  # (fork)
        cid = cid_match.group(1)
        return [mp4_url.replace("playlist.m3u8", f"{cid}_{tier}_w.mp4") for tier in DMM_WIDE_TIERS]  # (fork)
