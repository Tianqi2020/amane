"""JavTrailers (javtrailers.com) 作品页: 影片兜底来源 (第三段), 补日文标题 / 发售日 / 片长 / 演员日文名 / 导演 / 封面 / 剧照.

站点是 Nuxt 3 (SSR), 直连可达 (Cloudflare 代理, 无挑战页), 不需要 cookie. 数据都在页面内嵌的 ``<script id="__NUXT_DATA__">`` 里
(devalue 压平格式: 数组里的整数是指向同一数组的下标), 不是 JSON-LD, 也不用站点的 API (它的 token 写在页面配置里, 但没必要用).

地址形态与检索 (2026-12-15 实测):

- 详情页是 ``/video/<cid>`` (DMM 的 content id, 如 ``ssis00001`` / ``1stars00100`` / ``h_1275ncac00116`` / ``48midv00023``), **不是番号**, 因此
  ``/video/rctd072`` 一类自拼地址是 404 (带 ``www.`` 的主机会 301 到不带 ``www.`` 的主机). cid 的数字前缀 (``1`` / ``h_1275`` / ``48``) 无法由番号推出, 必须先检索.
- 站内检索 ``/search/<关键词>`` 是服务端渲染的页面, ``data["search-<关键词>-1"].hits`` 是第一页 (24 条, 模糊匹配, 精确的番号通常排在最前;
  ``rctd-072`` 与 ``rctd072`` 都能命中, 因此一律用小写 ``字母-数字`` 写法检索). 每条命中带 ``dvdId`` / ``contentId`` / ``releaseDate`` / 日英标题, 本来源只认
  ``dvdId`` 与查询番号相等的命中 (模糊命中的其它番号一律忽略; 站内没有这部片时第一页全是别的番号, 返回 ``None``).
- 同一个番号在站内可能有多部 (实测 MIDV-023: 2021 年现行版 ``midv00023`` 与 2010 年 Graffiti Japan 同号旧片 ``48midv00023``). 命中的发售日与参照发售日
  (``query.partial_result``) 都相差超过 ``javdatabase.DATE_TOLERANCE_DAYS`` (366 天) 的剔除; 剩下不止一部 (含没有参照日期时) 无法判断是哪部, 返回 ``None``, 不猜首条.
- 详情页 ``data["video-<cid>"].video``: ``dvdId`` / ``contentId`` / ``jpTitle`` / ``title`` (英文机翻) / ``zhTitle`` (中文机翻) / ``releaseDate`` (UTC, 要换成日本时间) /
  ``duration`` (分钟) / ``director`` / ``jpDirector`` / ``studio.jpName`` / ``series.jpName`` / ``casts[].jpName`` / ``categories[].jpName`` / ``image`` (``…pl.jpg``) /
  ``gallery`` / ``trailerG`` / ``nowPrinting``. 不存在的 cid 返回 HTTP 404.

字段取舍:

- 标题只取 ``jpTitle``. 英文与中文标题都是机器翻译 (实测 STARS-100 的 ``zhTitle`` 是 "Wakai SoDstar AV Debut" 这样的英文, SSIS-001 的中文标题把人名译歪),
  不拿来补. 兜底来源也不进「按语言展开的获取节点」(那是字段链里 ``MULTI_LANGUAGE`` 来源的机制), 所以本来源不声明多语言.
- 演员取 ``casts[].jpName`` (日文名, 站内没有中文名; 实测 12 部样本的 ``casts`` 条目都没有 ``zhName``). 站点没有性别字段, 性别记为未知
  (``casts`` 是站内收录的演员, 实测都是女优, 但页面没有明说). 较老的片 ``casts`` 常为空 (RCTD-072 / NCAC-116 / YLWN-247 都是空), 此时不产出演员.
- ``nowPrinting`` 为真 (实测 RCTD-072: DMM 的 ``1rctd00072pl.jpg`` 是 302 到 ``now_printing`` 占位图) 时**不产出封面也不产出剧照**; 地址里带 ``now_printing`` /
  ``noimage`` 的图也一律排除. 封面是 DMM 图床的 ``…pl.jpg`` (横版, 竖版由它推导), 剧照 ``gallery`` 是 ``pics.dmm.co.jp`` 的 ``…-N.jpg`` 小样图,
  统一换成高清副本 ``…jp-N.jpg`` (同 avbase / dmm).

**图片不是站点自己的图床**: 封面与剧照都指向 ``pics.dmm.co.jp`` (个别新片是 ``pics.r18.com``), 站点自己的域名只有预告的转发 (``media.javtrailers.com``, 不收; 收页面同时给的 DMM 原地址). DMM 下架的片
(RCTD-072) 站点标 ``nowPrinting``, 剧照地址虽然列了 20 张, 取下来是 302 到占位图; 所以本来源**不能**为下架片提供剧照 (见 docs/dev/crawlers.md).

- ``rescue_fields`` 声明 标题 / 发售日 / 片长 / 导演 / 片商 / 系列 / 演员 / 封面 / 缩略图 / 剧照; 片商与系列只取日文名 (英文名是站点的翻译), 预告只给 DMM 服务器的地址.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, override
from urllib.parse import quote, urlsplit

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..host_gate import paced, site_interval
from ..http import capture_detail
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import is_same_number
from .dmm import DmmCrawler
from .dmm_cdn import PICS_CDN, image_candidates, poster_candidates
from .javdatabase import date_conflicts, reference_dates

HOST = "javtrailers.com"
MIN_INTERVAL = 5.0
"""同一主机相邻请求的最小间隔 (秒)."""
JST = timezone(timedelta(hours=9))

_NUMBER_SPLIT = re.compile(r"^(\d*[a-z]+)[-_ ]?(\d+)$")
_PAYLOAD = re.compile(r'<script[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_PLACEHOLDER = re.compile(r"now_printing|nowprinting|noimage|no-image", re.IGNORECASE)
_TRAILING_ALIASES = re.compile(r"\s*[（(][^）)]*[）)]\s*$")
_SAMPLE_NUM = re.compile(r"-(?P<num>\d+)\.jpg$")
_REACTIVE_TAGS = frozenset({"Reactive", "ShallowReactive", "Ref", "ShallowRef"})
_MAX_DEPTH = 12


def _dmm_trailers(url: str) -> list[str]:
    """(fork) 只收 DMM 自家服务器上的预告原地址 (页面的 ``trailer``; ``trailerG`` 是站点自己域名的转发, 不收).
    番号对不对得上由引擎核对 (``media_urls.trailer_matches``); HLS 清单换成直链 MP4 的各档."""
    host = urlsplit(url).hostname or ""
    if not host.endswith(".dmm.co.jp"):
        return []
    return DmmCrawler._derive_fanza_trailers(url) if url.endswith(".m3u8") else [url]


def search_keyword(number: str) -> str | None:
    """番号 → 站内检索关键词 (小写 ``字母-数字``); 拆不出「字母 + 数字」两部分返回 ``None``."""
    match = _NUMBER_SPLIT.match(number.strip().lower())
    if match is None:
        return None
    return f"{match.group(1)}-{match.group(2)}"


def search_url(base_url: str, number: str) -> str | None:
    keyword = search_keyword(number)
    return None if keyword is None else f"{base_url}/search/{quote(keyword)}"


def video_url(base_url: str, content_id: str) -> str:
    return f"{base_url}/video/{quote(content_id, safe='')}"


def _revive(table: list[Any], index: Any, depth: int = 0) -> Any:
    """devalue 压平数组里取下标处的值并还原成嵌套的 dict / list; 数字下标之外的值原样返回 (不会出现, 防御)."""
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(table) or depth > _MAX_DEPTH:
        return None
    value = table[index]
    if isinstance(value, list):
        if len(value) == 2 and isinstance(value[0], str) and value[0] in _REACTIVE_TAGS:
            return _revive(table, value[1], depth + 1)  # Reactive 包装也算一层, 自指时靠深度上限终止
        return [_revive(table, item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {key: _revive(table, item, depth + 1) for key, item in value.items()}
    return value


def parse_payload(text: str, key_prefix: str) -> dict[str, Any] | None:
    """页面 → ``__NUXT_DATA__`` 里 ``data`` 下第一个以 ``key_prefix`` 开头的条目; 页面没有内嵌数据 (不是站点应用页) 抛 ``SourceError``, 没有该条目返回 ``None``."""
    found = _PAYLOAD.search(text)
    if found is None:
        raise SourceError(FailureReason.PARSE_ERROR, detail="页面没有 __NUXT_DATA__ (不是站点应用页, 可能是拦截页)")
    try:
        table = json.loads(found.group(1))
    except ValueError as exc:
        raise SourceError(FailureReason.PARSE_ERROR, detail="__NUXT_DATA__ 不是合法 JSON") from exc
    if not isinstance(table, list) or not table:
        raise SourceError(FailureReason.PARSE_ERROR, detail="__NUXT_DATA__ 结构不符")
    root = _revive(table, 0)
    data = root.get("data") if isinstance(root, dict) else None
    if not isinstance(data, dict):
        return None  # 站点自己的错误页 (404) 也是应用页, 但没有 data
    for key, entry in data.items():
        if key.startswith(key_prefix) and not key.startswith("video-suggestions"):
            return entry if isinstance(entry, dict) else None
    return None


def parse_search_hits(text: str) -> list[dict[str, Any]]:
    """检索页 → 第一页命中列表 (每条含 ``dvdId`` / ``contentId`` / ``releaseDate``); 没有命中是空列表."""
    entry = parse_payload(text, "search-")
    hits = entry.get("hits") if entry else None
    return [hit for hit in hits if isinstance(hit, dict)] if isinstance(hits, list) else []


def to_jst_date(value: object) -> str | None:
    """站点的 ``releaseDate`` 是 UTC 时刻 (``2021-02-17T16:00:00.000Z`` = 日本时间 2021-02-18), 换成日本时间的日期 ``YYYY-MM-DD``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(JST).date().isoformat()


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _sample_url(url: str) -> str:
    """DMM 图床的 medium 样品图 ``…-N.jpg`` (小样图) → 高清副本 ``…jp-N.jpg``; 其它图床原样."""
    if not url.startswith(f"{PICS_CDN}/"):
        return url
    match = _SAMPLE_NUM.search(url)
    if match is None:
        return url
    stem = url[: match.start()].removesuffix("js").removesuffix("jp")
    return f"{stem}jp-{match.group('num')}.jpg"


def _images(video: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """(竖版封面, 横版封面, 剧照); ``nowPrinting`` 或地址是占位图时对应的图一律不产出."""
    if video.get("nowPrinting"):
        return [], [], []
    cover = _text(video.get("image"))
    thumbs = image_candidates(cover) if cover and not _PLACEHOLDER.search(cover) else []
    posters = poster_candidates(cover) if thumbs else []
    stills = [
        _sample_url(url)
        for item in _list(video.get("gallery"))
        if (url := _text(item)) and not _PLACEHOLDER.search(url)
    ]
    return posters, thumbs, list(dict.fromkeys(stills))


def parse_video(entry: dict[str, Any], url: str) -> MediaMetadata | None:
    """详情页条目 → 元数据; 没有 ``video`` 或没有 ``dvdId`` 返回 ``None``. 页面品番与查询番号是否相符由调用方核对."""
    video = entry.get("video")
    if not isinstance(video, dict):
        return None
    number = _text(video.get("dvdId"))
    if not number:
        return None
    runtime = video.get("duration")
    posters, thumbs, stills = _images(video)
    actors = [
        FilmActor(name=name)
        for cast in _list(video.get("casts"))
        # 名字后面括号里是别名 / 旧名 (「ミュウ（夏目ミュウ、春川リサ、…）」), 取括号前的署名.
        if isinstance(cast, dict) and (name := _TRAILING_ALIASES.sub("", _text(cast.get("jpName"))))
    ]
    # (fork) 片商与系列只取日文名: 英文名是站点的翻译.
    studio, series = (
        _text(block.get("jpName")) if isinstance(block := video.get(key), dict) else "" for key in ("studio", "series")
    )
    director = _text(video.get("jpDirector"))
    trailers = _dmm_trailers(_text(video.get("trailer")))  # (fork)
    return MediaMetadata(
        number=number.upper(),
        title=_text(video.get("jpTitle")) or None,
        actors=[a for a in actors if a.name],
        release=to_jst_date(video.get("releaseDate")),
        runtime=runtime if isinstance(runtime, int) and not isinstance(runtime, bool) and runtime > 0 else None,
        directors=[director] if director else [],
        studio=studio or None,
        series=series or None,
        tags=[
            tag
            for category in _list(video.get("categories"))
            if isinstance(category, dict) and (tag := _text(category.get("jpName")))
        ],
        poster_urls=posters,
        thumb_urls=thumbs,
        extrafanart=stills,
        trailer_urls=trailers,
        external_id=_text(video.get("contentId")) or None,
        source_url=url,
    )


def pick_candidate(hits: list[dict[str, Any]], number: str, references: list[date]) -> dict[str, Any] | None:
    """检索命中里选出与查询同一部的那条: ``dvdId`` 相等且发售日不与参照冲突, 恰好一条才算; 零条或多条 (同号多部分不清) 返回 ``None``."""
    same = [hit for hit in hits if is_same_number(_text(hit.get("dvdId")), number) and _text(hit.get("contentId"))]
    kept = [hit for hit in same if not date_conflicts(to_jst_date(hit.get("releaseDate")), references)]
    return kept[0] if len(kept) == 1 else None


class JavTrailersCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVTRAILERS,
            base_url="https://javtrailers.com",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.RELEASE,
                    MetadataField.RUNTIME,
                    MetadataField.DIRECTORS,
                    MetadataField.STUDIO,
                    MetadataField.SERIES,
                    MetadataField.ACTORS,
                    MetadataField.POSTER_URLS,
                    MetadataField.THUMB_URLS,
                    MetadataField.EXTRAFANART,
                    MetadataField.TRAILER_URLS,  # (fork) 解析只给 DMM 自家服务器的地址
                }
            ),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return search_keyword(query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            url = await self._search(query, options)
            if url is None:
                return None
            return await self._load(url, query.number, reference_dates(query.partial_result))

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        """检索 → 同一部的详情页网址 (没有 / 分不清返回 ``None``)."""
        url = search_url(self.base_url, query.number)
        if url is None:
            return None
        text = await self._get(url)
        if text is None:
            return None
        hits = parse_search_hits(text)
        hit = pick_candidate(hits, query.number, reference_dates(query.partial_result))
        if hit is None:
            self.logger.info("javtrailers no unique hit", number=query.number, same_number=len(hits))
            return None
        return video_url(self.base_url, _text(hit["contentId"]))

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._load(url, None, [])

    async def _get(self, url: str) -> str | None:
        """取页 (经主机门限速); 404 是「站内没有」(``None``), 其它失败冒泡."""
        try:
            return await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.JAVTRAILERS, MIN_INTERVAL),
                lambda: self.client.get_html(url, cookies=self.cookies),
            )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise

    async def _load(self, url: str, number: str | None, references: list[date]) -> MediaMetadata | None:
        """取详情页并解析; 404 / 不是影片页 / 页面品番与查询番号不等 / 发售日与参照差太多都是「站内没有这部片」(``None``)."""
        text = await self._get(url)
        if text is None:
            return None
        entry = parse_payload(text, "video-")
        parsed = parse_video(entry, url) if entry is not None else None
        if parsed is None:
            return None
        if number is not None and not is_same_number(parsed.number, number):
            return None
        if date_conflicts(parsed.release, references):
            self.logger.info("javtrailers rejected: release date far from reference", number=parsed.number)
            return None
        return parsed
