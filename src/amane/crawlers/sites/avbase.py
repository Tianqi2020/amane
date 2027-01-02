"""数据落在页面内嵌的 Next.js 服务端结构, 站点无公开 API (``/api`` 404 且 robots 禁止), 因此解析 ``__NEXT_DATA__`` 而不做 DOM 启发式.

番号不能直达: ``/works/{番号}`` 返回 404, 规范条目是 ``/works/{prefix}:{work_id}``. 检索 ``/works?q=``
是模糊匹配, 取首条会误命中同前缀的其它作品, 因此只接受 ``work_id`` 归一后相等的候选, 或仅差开头数字段且唯一的候选.
站点对分隔符与开头数字段的容忍度不一致 (有的番号去掉短横线可检索到, 有的必须带; 有的省略数字段), 故逐个尝试候选查询形态.

``casts[].actor.note`` 是唯一性别线索, 只有 ``男優`` 判为男优, 其余保持 ``unknown`` —— 自由文本无法
推出女优. 封面 / 海报 / 剧照取自 ``work.products``; 前两者按商品顺序拼候选链, 剧照只取首选商品一组.
``iteminfo.description`` 是截断文本, 不取.

(fork) 下架片剧照兜底: ``extrafanart`` 保持上游语义, 核对过的剧照另写进快照独立字段 ``verified_stills``, 只含**非 DMM 主机**的 (duga 的 ``pic.duga.jp`` 等; DMM 地址下架后就是占位图, 主链上本来就有), 且只取
商品编号 (``product_id``) 能核对回本番号的商品 (``work_key`` 相同, 或仅差开头数字段): 2026-12-15 审计里 STSK-020 挂的 duga 商品
``shirouto39-0020``、NCAC-116 的 ``shinseiki-0098`` 按编号都核不上. DUGA 的编号是它自家的「商家-序号」, 多数片本来就对不上番号, 所以
编号核不上时再按内容旁证 (``_corroborated``): 同一 work 里要有一件番号核得上的商品, 与这件 DUGA 商品的标题 (只许打码字不同)、片商 / 厂牌、
时长 (差 ``_RUNTIME_SLACK`` 分钟内) 都一致. avbase 仍只在常规兜底里补演员与厂牌 (``rescue_fields`` 不变),
它的剧照只在刮削的「只补剧照」回合里用 (``aggregate/stills_rescue``), 首张下不到就弃该站全部剧照.
"""

from __future__ import annotations

import re
import unicodedata  # (fork) 下架片剧照兜底 (标题比对用)
from typing import Any
from urllib.parse import quote, urlsplit  # (fork) 下架片剧照兜底 (_is_dmm 用)

from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.plugins.models import SourceTrait

from ..base import Crawler, CrawlerProfile
from ..editions import parse_cid  # (fork) 下架片剧照兜底 (DMM 商品编号带店铺前缀)
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import NumberMatch, next_data_props, number_match, number_variants, prefix_digits
from .dmm_cdn import PICS_CDN, image_candidates, poster_candidates, poster_image_candidates

# JS Date.toString(): "Thu Feb 18 2021 09:00:00 GMT+0900 (Japan Standard Time)"; 星期前缀可选.
_JS_DATE_RE = re.compile(r"^(?:[A-Za-z]{3} )?(?P<mon>[A-Za-z]{3}) (?P<day>\d{1,2}) (?P<year>\d{4})\b")
# iteminfo.volume 兼有分钟数字串与时长时钟串两种形态.
_CLOCK_RE = re.compile(r"^(?P<h>\d+):(?P<min>\d{2}):(?P<sec>\d{2})$")
# 无分隔符番号插入短横线: 字母结尾 + 数字尾段 (SSIS497 → SSIS-497); 含 "_" 的日期号不匹配.
_DASHABLE_RE = re.compile(r"^(?P<head>.*[A-Za-z])(?P<digits>\d+)$")
# DMM 样品图编号: medium 是 js-N / -N, 高清副本是 jp-N.
_SAMPLE_NUM_RE = re.compile(r"-(?P<num>\d+)\.jpg$")
_MONTHS: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MALE_NOTE = "男優"


class AvbaseCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        # 兜底来源 (第三段): 补演员与厂牌 (publisher, 商品的 label: 主链站都没有时, 比旧 NFO 可靠). 站点的标题 / 简介是聚合站的二手改写,
        # 不拿来补主链上已有的缺口.
        return CrawlerProfile(  # (fork)
            name=SiteName.AVBASE,
            base_url="https://www.avbase.net",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.ACTORS, MetadataField.PUBLISHER}),
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = query.number.strip()
        if not number:
            return None
        key = work_key(number)
        if not key:
            return None
        for variant in number_variants(number):
            for form in query_forms(variant):
                url = await self._search_form(form, key)
                if url:
                    return url
        # 搜不到 = 站内查无此片, 不是请求出错.
        raise SourceError(FailureReason.NOT_FOUND, detail=number)  # (fork)

    async def _search_form(self, term: str, key: str) -> str | None:
        text = await self.client.get_html(f"{self.base_url}/works?q={quote(term)}", cookies=self.cookies)
        props = next_data_props(text)
        works = props.get("works") if props else None
        if not isinstance(works, list):
            return None
        candidates = _select_works(works, key)
        picked = pick_candidate(candidates, key)
        if picked is None:
            return None
        return work_url(self.base_url, _text(picked.get("prefix")), _text(picked.get("work_id")))

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=self.cookies)
        props = next_data_props(text)
        work = props.get("work") if props else None
        if not isinstance(work, dict):
            return None
        return build_metadata(work, url=url)


def work_url(base_url: str, prefix: str, work_id: str) -> str:
    """规范条目 URL: 有 prefix 时 ``/works/{prefix}:{work_id}``, 无 prefix 时 ``/works/{work_id}``."""
    path = f"{quote(prefix, safe='')}:{quote(work_id, safe='')}" if prefix else quote(work_id, safe="")
    return f"{base_url}/works/{path}"


def query_forms(number: str) -> list[str]:
    """检索候选形态: 原样 → 去分隔符 → 补短横线. 顺序即尝试顺序, 重复项丢弃.

    站点对同一形态的处理不一致, 因此不能只发一种; 补短横线只在原串没有短横线时产生新形态.
    """
    forms: list[str] = []
    for form in (number, number.replace("-", "").replace(" ", "")):
        if form and form not in forms:
            forms.append(form)
    if "-" not in number:
        match = _DASHABLE_RE.fullmatch(number.replace(" ", ""))
        if match and (dashed := f"{match.group('head')}-{match.group('digits')}") not in forms:
            forms.append(dashed)
    return forms


def work_key(value: str) -> str:
    """番号归一: 去除分隔符与大小写差异, 并消除数字段的前导零 (SSIS-049 与 SSIS-49 同一部)."""
    compact = re.sub(r"[^0-9a-z]+", "", value.casefold())
    return "".join(str(int(part)) if part.isdigit() else part for part in re.findall(r"\d+|[a-z]+", compact))


def _select_works(works: list[Any], key: str) -> list[dict[str, Any]]:
    """同一 ``work_id`` 的条目全保留, 供 ``pick_candidate`` 打破平局.

    work_id 可能省略番号开头的数字段 (GGH-009 对应 723GGH-009); 精确优先, 仅差数字段时该
    work_id 须唯一, 与 javdb / javbus / mgstage 的判定一致.
    """
    candidates = [w for w in works if isinstance(w, dict)]
    exact: list[dict[str, Any]] = []
    loose: dict[str, list[dict[str, Any]]] = {}
    for work in candidates:
        found = work_key(_text(work.get("work_id")))
        match = number_match(found, key)
        if found == key or match is NumberMatch.EXACT:
            exact.append(work)
        elif match is NumberMatch.WITHOUT_LEADING_DIGITS:
            loose.setdefault(found, []).append(work)
    if exact:
        return exact
    return next(iter(loose.values())) if len(loose) == 1 else []


def pick_candidate(candidates: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    """同 ``work_id`` 多条目时择一: 先取 products 含本番号的候选, 再取无 prefix 的规范条目.

    两个信号都无法唯一确定时返回 ``None`` —— 站点不存在把无关番号拼成详情页的行为, 但名寄せ前缀会
    让不同作品共用同一个 ``work_id``, 猜错等于把无关作品写成目标番号.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    ranked = [w for w in candidates if has_number_product(w, key)]
    pool = ranked or candidates
    if len(pool) == 1:
        return pool[0]
    plain = [w for w in pool if not _text(w.get("prefix"))]
    return plain[0] if len(plain) == 1 else None


def has_number_product(work: dict[str, Any], key: str) -> bool:
    """同一作品的多个 SKU 商品 (midv00852 / midv852 / midv852bod) 同在一份 products 里, 因此本判据只在多个 ``work`` 候选之间打破平局.

    命中可信, 未命中不构成对候选的否定: FANZA content_id 带前导数字的厂牌 (118abf355 / 1dldss00529 /
    1jimmy011) 归一后不等于番号, 实测 29 件有 FANZA 商品的作品中仅 21 件命中. ``pick_candidate`` 因此取
    ``ranked or candidates``, 不得改为按本判据过滤 —— 那样会把正确条目判掉.
    """
    products = work.get("products")
    if not isinstance(products, list):
        return False
    return any(work_key(_text(p.get("product_id"))) == key for p in products if isinstance(p, dict))


def build_metadata(work: dict[str, Any], *, url: str) -> MediaMetadata | None:
    number = _text(work.get("work_id"))
    if not number:
        return None
    raw_products = work.get("products")
    products = [p for p in raw_products if isinstance(p, dict)] if isinstance(raw_products, list) else []
    poster_urls, thumb_urls, extrafanart = _build_images(products)
    return MediaMetadata(
        number=number,
        title=_text(work.get("title")) or None,
        actors=_build_actors(work.get("casts")),
        studio=_product_name(products, "maker"),
        publisher=_product_name(products, "label"),
        series=_product_name(products, "series"),
        release=parse_js_date(_text(work.get("min_date"))),
        runtime=first_runtime(products),
        tags=_build_tags(work.get("genres")),
        directors=_build_directors(products),
        poster_urls=poster_urls,
        thumb_urls=thumb_urls,
        extrafanart=extrafanart,
        verified_stills=verified_stills(products, number),  # (fork) 下架片剧照兜底: 非 DMM、商品编号核对得上的剧照
        source_url=url,
    )


def _build_images(products: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
    """商品图 → (海报, 封面, 剧照).

    同一作品常有多店商品 (fanza / mgstage / duga); 封面与海报成对的商品排链首, 其余商品按站点
    顺序追加候选. 首发地址失效 (404 / 占位图) 时由下载层顺延到下一商品的图; 剧照没有组级容器,
    仍只取一组.
    """
    preferred = _image_product(products)
    if preferred is None:
        return [], [], []
    poster_urls: list[str] = []
    thumb_urls: list[str] = []
    for product in (preferred, *(item for item in products if item is not preferred)):
        cover = _text(product.get("image_url"))
        poster = _text(product.get("thumbnail_url"))
        thumb_urls.extend(image_candidates(cover) if cover else [])
        # (fork)
        poster_urls.extend(poster_image_candidates(poster) if poster else (poster_candidates(cover) if cover else []))
    return (
        list(dict.fromkeys(poster_urls)),
        list(dict.fromkeys(thumb_urls)),
        _sample_urls(products, preferred=preferred),
    )


def _image_product(products: list[dict[str, Any]]) -> dict[str, Any] | None:
    """候选链首位: 封面与海报成对且不同的商品优先; 都不成对时取第一个有图的商品."""
    candidates = [p for p in products if _text(p.get("image_url")) or _text(p.get("thumbnail_url"))]
    if not candidates:
        return None
    for product in candidates:
        cover = _text(product.get("image_url"))
        poster = _text(product.get("thumbnail_url"))
        if cover and poster and cover != poster:
            return product
    return candidates[0]


def _sample_urls(products: list[dict[str, Any]], *, preferred: dict[str, Any]) -> list[str]:
    """优先取选中商品的剧照; 该商品没有剧照时回退到第一个有剧照的商品."""
    for product in (preferred, *products):
        raw = product.get("sample_image_urls")
        if not isinstance(raw, list):
            continue
        urls: list[str] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = _text(item.get("l")) or _text(item.get("s"))
            if url:
                urls.append(_sample_url(url))
        if urls:
            return list(dict.fromkeys(urls))
    return []


_DMM_HOSTS = ("dmm.co.jp", "dmm.com")  # (fork) 下架片剧照兜底


def _is_dmm(url: str) -> bool:  # (fork) 下架片剧照兜底
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in _DMM_HOSTS)


def _product_matches(product: dict[str, Any], number: str) -> bool:
    """(fork) 商品编号能否核对回本番号: ``work_key`` 相同 (``zmen-0022`` = ``ZMEN-022``), 或仅差开头数字段 (``549STSK-020``)."""
    product_id = _text(product.get("product_id"))
    if not product_id or not number:
        return False
    if work_key(product_id) == work_key(number):
        return True
    return number_match(product_id, number) in (NumberMatch.EXACT, NumberMatch.WITHOUT_LEADING_DIGITS)


def verified_stills(products: list[dict[str, Any]], number: str) -> list[str]:
    """(fork) 下架片剧照兜底用的剧照: 第一个核对得上、且有非 DMM 主机剧照的商品的那一组 (大图 ``l`` 优先); 没有为空. 先看商品编号核得上的,
    都没有再看按内容旁证认下的 DUGA 商品 (``_corroborated``)."""
    for matches in (_product_matches, lambda p, n: _corroborated(p, products, n)):
        for product in products:
            urls = _non_dmm_samples(product)
            if urls and matches(product, number):
                return urls
    return []


def _non_dmm_samples(product: dict[str, Any]) -> list[str]:  # (fork) 下架片剧照兜底
    raw = product.get("sample_image_urls")
    if not isinstance(raw, list):
        return []
    urls = [
        url
        for item in raw
        if isinstance(item, dict) and (url := _text(item.get("l")) or _text(item.get("s"))) and not _is_dmm(url)
    ]
    return list(dict.fromkeys(urls))


_RUNTIME_SLACK = 2  # (fork) 下架片剧照兜底: 各商城的时长常差一两分钟
_MASKS = str.maketrans(dict.fromkeys("○●◯〇", "○"))  # (fork) 同上: 各商城打码用的字不一样
_NAME_PARTS = re.compile(r"[()（）【】]")  # (fork) 同上: ``million（ミリオン）`` 这类厂牌名两种写法都认


def _corroborated(product: dict[str, Any], products: list[dict[str, Any]], number: str) -> bool:
    """(fork) 编号核不上的 DUGA 商品能否按内容认作本番号: 有一件番号核得上的商品与它标题、片商 / 厂牌、时长都一致. 缺任何一项都不认;
    编号的字母段就是番号字母段而数字不同的 (``zmen-0075`` 对 ``ZMEN-072``) 是另一个品番, 不认."""
    if product.get("source") != "duga":
        return False
    own, wanted = prefix_digits(_text(product.get("product_id"))), prefix_digits(number)
    if own and wanted and own[0] == wanted[0] and own[1] != wanted[1]:
        return False
    return any(_same_content(product, anchor) for anchor in products if _is_anchor(anchor, number))


def _is_anchor(product: dict[str, Any], number: str) -> bool:  # (fork) 下架片剧照兜底
    """番号核得上的商品; FANZA 的商品编号带店铺前缀 (``h_1275ncac116``), 按编号拆开比."""
    if _product_matches(product, number):
        return True
    if product.get("source") != "fanza":
        return False
    cid = parse_cid(_text(product.get("product_id")))
    wanted = prefix_digits(number)
    return bool(cid and wanted and not cid.suffix and (cid.prefix.upper(), int(cid.digits)) == wanted)


def _same_content(product: dict[str, Any], anchor: dict[str, Any]) -> bool:  # (fork) 下架片剧照兜底
    runtime, other = parse_runtime(_volume(product)), parse_runtime(_volume(anchor))
    if runtime is None or other is None or abs(runtime - other) > _RUNTIME_SLACK:
        return False
    if not _company_keys(product) & _company_keys(anchor):
        return False
    title, reference = _title_chars(product), _title_chars(anchor)
    # 不去括号内容: 「【AIリマスター版】」这类版本标记正是区别所在.
    return (
        bool(title)
        and len(title) == len(reference)
        and all(a == b or "○" in (a, b) for a, b in zip(title, reference, strict=True))
    )


def _volume(product: dict[str, Any]) -> str:  # (fork) 下架片剧照兜底: mgstage 写 ``147分``
    return _iteminfo(product, "volume").removesuffix("分")


def _title_chars(product: dict[str, Any]) -> str:  # (fork) 下架片剧照兜底
    text = unicodedata.normalize("NFKC", _text(product.get("title"))).translate(_MASKS).casefold()
    return "".join(ch for ch in text if ch == "○" or unicodedata.category(ch)[0] in "LN")


def _company_keys(product: dict[str, Any]) -> set[str]:  # (fork) 下架片剧照兜底
    keys: set[str] = set()
    for field in ("maker", "label"):
        named = product.get(field)
        name = unicodedata.normalize("NFKC", _text(named.get("name")) if isinstance(named, dict) else "")
        for part in (name, *_NAME_PARTS.split(name)):
            if key := "".join(ch for ch in part if unicodedata.category(ch)[0] in "LN").casefold():
                keys.add(key)
    return keys


def _sample_url(url: str) -> str:
    """DMM 商品把 medium 样品图放在 l 字段 (js-N / -N); 同 CDN 的高清副本是 jp-N, 其它 CDN 原样."""
    if not url.startswith(f"{PICS_CDN}/"):
        return url
    match = _SAMPLE_NUM_RE.search(url)
    if match is None:
        return url
    stem = url[: match.start()].removesuffix("js").removesuffix("jp")
    return f"{stem}jp-{match.group('num')}.jpg"


def _build_actors(casts: object) -> list[FilmActor]:
    if not isinstance(casts, list):
        return []
    actors: list[FilmActor] = []
    for entry in casts:
        if not isinstance(entry, dict):
            continue
        actor = entry.get("actor")
        if not isinstance(actor, dict):
            continue
        name = _text(actor.get("name"))
        if not name:
            continue
        gender = ActorGender.MALE if _text(actor.get("note")) == _MALE_NOTE else ActorGender.UNKNOWN
        actors.append(FilmActor(name=name, gender=gender))
    return actors


def _build_tags(genres: object) -> list[str]:
    if not isinstance(genres, list):
        return []
    return [name for g in genres if isinstance(g, dict) and (name := _text(g.get("name")))]


def _build_directors(products: list[dict[str, Any]]) -> list[str]:
    for product in products:
        director = _iteminfo(product, "director")
        if director:
            return [director]
    return []


def first_runtime(products: list[dict[str, Any]]) -> int | None:
    for product in products:
        runtime = parse_runtime(_iteminfo(product, "volume"))
        if runtime is not None:
            return runtime
    return None


def _product_name(products: list[dict[str, Any]], key: str) -> str | None:
    for product in products:
        named = product.get(key)
        if isinstance(named, dict) and (name := _text(named.get("name"))):
            return name
    return None


def _iteminfo(product: dict[str, Any], key: str) -> str:
    iteminfo = product.get("iteminfo")
    if not isinstance(iteminfo, dict):
        return ""
    return _text(iteminfo.get(key))


def parse_runtime(value: str) -> int | None:
    # (fork)
    """``"143"`` / ``"143分"`` 取分钟数; ``"1:49:00"`` 按时钟串换算; 其它形态不猜."""
    if not value:
        return None
    value = value.removesuffix("分").strip()  # (fork)
    if value.isdigit():
        return int(value)
    match = _CLOCK_RE.fullmatch(value)
    if not match:
        return None
    return int(match.group("h")) * 60 + int(match.group("min"))


def parse_js_date(value: str) -> str | None:
    """``min_date`` 只有 JS ``Date.toString()`` 一种形态 (全部样本无反例); 正则止于年份, 不依赖时刻分量."""
    match = _JS_DATE_RE.match(value)
    if not match:
        return None
    month = _MONTHS.get(match.group("mon").casefold())
    if month is None:
        return None
    return f"{int(match.group('year')):04d}-{month:02d}-{int(match.group('day')):02d}"


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
