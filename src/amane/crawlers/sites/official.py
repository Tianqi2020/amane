"""按系列前缀或前序 studio 路由到制作商官网.

优先级: ``config.official_routes`` → ``MANUFACTURER_SERIES`` → ``MANUFACTURER_ALIASES``.
Outvision/Will 集团共用同一 CMS, 详情页 HTML 结构一致.
"""

import re
from enum import StrEnum
from typing import TYPE_CHECKING, override

from parsel import Selector

from ...enums import SiteName
from ...net.connectivity import ConnectivityOutcome, probe_get
from ...net.errors import FailureReason, SourceError
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text
from .official_legacy import parse_legacy_page

if TYPE_CHECKING:
    from ...config import SiteConfig


class Manufacturer(StrEnum):
    ATTACKERS = "attackers"
    BEFREE = "befree"
    BI = "bi"
    BIBIAN = "bibian"
    DAS = "das"
    EBODY = "ebody"
    FITCH = "fitch"
    HAJIME_KIKAKU = "hajime_kikaku"
    HONNAKA = "honnaka"
    HUNTER = "hunter"
    IDEA_POCKET = "idea_pocket"
    KAWAII = "kawaii"
    KIRAKIRA = "kirakira"
    MADONNA = "madonna"
    MIMAN = "miman"
    MKO_LABO = "mko_labo"
    MOODYZ = "moodyz"
    MUKU = "muku"
    MVG = "mvg"
    NANPA_JAPAN = "nanpa_japan"
    OPPAI = "oppai"
    OPERA = "opera"
    PREMIUM_BEAUTY = "premium_beauty"
    ROOKIE = "rookie"
    S1 = "s1"
    TAMEIKEGORO = "tameikegoro"
    TOSATSU = "tosatsu"
    V = "v"
    WANZ_FACTORY = "wanz_factory"


MANUFACTURER_DOMAINS: dict[Manufacturer, str] = {
    Manufacturer.ATTACKERS: "attackers.net",
    Manufacturer.BEFREE: "befreebe.com",
    Manufacturer.BI: "bi-av.com",
    Manufacturer.BIBIAN: "bibian-av.com",
    Manufacturer.DAS: "dasdas.jp",
    Manufacturer.EBODY: "www.av-e-body.com",
    Manufacturer.FITCH: "fitch-av.com",
    Manufacturer.HAJIME_KIKAKU: "hajimekikaku.com",
    Manufacturer.HONNAKA: "honnaka.jp",
    Manufacturer.HUNTER: "hhh-av.com",
    Manufacturer.IDEA_POCKET: "ideapocket.com",
    Manufacturer.KAWAII: "kawaiikawaii.jp",
    Manufacturer.KIRAKIRA: "kirakira-av.com",
    Manufacturer.MADONNA: "www.madonna-av.com",
    Manufacturer.MIMAN: "miman.jp",
    Manufacturer.MKO_LABO: "mko-labo.net",
    Manufacturer.MOODYZ: "moodyz.com",
    Manufacturer.MUKU: "muku.tv",
    Manufacturer.MVG: "mvg.jp",
    Manufacturer.NANPA_JAPAN: "nanpa-japan.jp",
    Manufacturer.OPPAI: "oppai-av.com",
    Manufacturer.OPERA: "av-opera.jp",
    Manufacturer.PREMIUM_BEAUTY: "premium-beauty.com",
    Manufacturer.ROOKIE: "rookie-av.jp",
    Manufacturer.S1: "s1s1s1.com",
    Manufacturer.TAMEIKEGORO: "tameikegoro.jp",
    Manufacturer.TOSATSU: "to-satsu.com",
    Manufacturer.V: "v-av.com",
    Manufacturer.WANZ_FACTORY: "www.wanz-factory.com",
}


MANUFACTURER_SERIES: dict[Manufacturer, list[str]] = {
    Manufacturer.S1: [
        "sivr",
        "ssis",
        "ssni",
        "sone",
        "snos",
        "snis",
        "soe",
        "oned",
        "one",
        "onsd",
        "ofje",
        "sps",
        "tksoe",
    ],
    Manufacturer.MOODYZ: [
        "mdvr",
        "midv",
        "mide",
        "midd",
        "mibd",
        "mimk",
        "miid",
        "migd",
        "mifd",
        "miae",
        "miad",
        "miaa",
        "mdl",
        "mdj",
        "mdi",
        "mdg",
        "mdf",
        "mde",
        "mdld",
        "mded",
        "mizd",
        "mird",
        "mdjd",
        "rmid",
        "mdid",
        "mdmd",
        "mimu",
        "mdpd",
        "mivd",
        "mdud",
        "mdgd",
        "mdvd",
        "mias",
        "miqd",
        "mint",
        "rmpd",
        "mdrd",
        "tkmide",
        "tkmidd",
        "kmide",
        "tkmigd",
        "mdfd",
        "rmwd",
        "miab",
        "mida",  # (fork)
    ],
    Manufacturer.MADONNA: [
        "juvr",
        "jusd",
        "juq",
        "juy",
        "jux",
        "jul",
        "juk",
        "juc",
        "jukd",
        "oba",
        "roeb",
        "roe",
        "ure",
        "mdon",
        "obe",
        "jums",
        "jur",  # (fork)
    ],
    Manufacturer.WANZ_FACTORY: ["wavr", "waaa", "bmw", "wanz"],
    Manufacturer.IDEA_POCKET: [
        "ipvr",
        "ipx",
        "ipz",
        "iptd",
        "ipsd",
        "idbd",
        "supd",
        "ipit",
        "and",
        "hpd",
        "tkipz",
        "ipzz",
        "cosd",
        "anpd",
        "dan",
        "alad",
        "kipx",
    ],
    Manufacturer.KIRAKIRA: ["kivr", "blk", "kibd", "kifd", "kird", "kisd", "set"],
    Manufacturer.EBODY: ["ebvr", "ebod", "mkck", "eyan", "ebwh"],  # (fork)
    Manufacturer.BI: ["cjvr", "cjod", "bbi", "bib", "cjob", "beb", "bid", "bist", "bwb"],
    Manufacturer.PREMIUM_BEAUTY: ["prvr", "pgd", "pred", "pbd", "pjd", "prtd", "pxd", "pid", "ptv", "prst"],  # (fork)
    Manufacturer.MIMAN: ["mmvr", "mmnd", "mmxd", "aom"],
    Manufacturer.TAMEIKEGORO: ["mevr", "meyd", "mbyd", "mdyd", "mnyd", "mfyd"],  # (fork)
    Manufacturer.FITCH: ["fcvr", "jufe", "jufd", "jfb", "juny", "nyb", "finh", "gcf", "nima", "fpre"],
    Manufacturer.KAWAII: ["kavr", "cawd", "kwbd", "kawd", "kwsr", "kwsd", "kane"],
    Manufacturer.BEFREE: ["bf"],
    Manufacturer.MUKU: ["mucd", "mudr", "mukd", "smcd", "mukc"],
    Manufacturer.ATTACKERS: [
        "atvr",
        "rbk",
        "rbd",
        "same",
        "shkd",
        "atid",
        "adn",
        "atkd",
        "jbd",
        "sspd",
        "atad",
        "azsd",
        "yuj",  # (fork)
    ],
    Manufacturer.MKO_LABO: ["mvr", "mism", "emlb"],
    Manufacturer.DAS: ["dsvr", "dass", "dazd", "dasd", "pla"],
    Manufacturer.MVG: ["mvbd", "mvsd"],
    Manufacturer.OPERA: ["opvr", "opbd", "opud"],
    Manufacturer.OPPAI: ["ppvr", "pppe", "ppbd", "pppd", "ppsd", "ppfd"],
    Manufacturer.V: ["vvvd", "vicd", "vizd", "vspd"],
    Manufacturer.TOSATSU: ["clvr", "stol", "club"],
    Manufacturer.BIBIAN: ["bbvr", "bban"],
    Manufacturer.HONNAKA: ["hnvr", "hmn", "hndb", "hnd", "krnd", "hnky", "hnjc", "hnse", "hnds"],  # (fork)
    Manufacturer.ROOKIE: ["rvr", "rbb", "rki"],
    Manufacturer.NANPA_JAPAN: ["njvr", "nnpj", "npjb", "npjs"],  # (fork)
    Manufacturer.HAJIME_KIKAKU: ["hjbb", "hjmo", "avgl"],
    Manufacturer.HUNTER: ["huntb", "hunta", "hunt", "hunbl", "royd", "tysf", "hublk", "huntc", "hhkl"],  # (fork)
}


MANUFACTURER_ALIASES: dict[Manufacturer, list[str]] = {
    Manufacturer.ATTACKERS: ["Attackers", "Atakkaazu", "アタッカーズ"],
    Manufacturer.BEFREE: ["BeFree"],
    Manufacturer.BI: ["痴女Heaven", "痴女ヘブン", "痴女天堂", "Bi", "美"],
    Manufacturer.BIBIAN: ["ビビアン", "Bibian"],
    Manufacturer.DAS: ["Das!", "ダスッ！", "DAS"],
    Manufacturer.EBODY: ["E-BODY", "E-body", "イーボディー", "イー-ボディー"],
    Manufacturer.FITCH: ["Fitch", "フィッチ"],
    Manufacturer.HAJIME_KIKAKU: ["はじめ企画", "はじめきかく", "Hajime Kikaku"],
    Manufacturer.HONNAKA: ["本中", "ほんなか"],
    Manufacturer.HUNTER: ["Hunter", "HHH"],
    Manufacturer.IDEA_POCKET: ["IDEA POCKET", "IDEAPOCKET", "Idea Pocket", "アイデアポケット"],
    Manufacturer.KAWAII: ["kawaii", "kawaii*", "カワイイ*"],
    Manufacturer.KIRAKIRA: ["kira☆kira", "kira*kira"],
    Manufacturer.MADONNA: ["Madonna", "マドンナ"],
    Manufacturer.MIMAN: ["未満", "Miman"],
    Manufacturer.MKO_LABO: ["えむっ娘ラボ", "Mko Labo"],
    Manufacturer.MOODYZ: ["MOODYZ", "ムーディーズ"],
    Manufacturer.MUKU: ["無垢"],
    Manufacturer.MVG: ["エムズ・ビデオ・グループ", "エムズビデオグループ", "M's Video Group", "MVG"],
    Manufacturer.NANPA_JAPAN: ["ナンパJAPAN", "Nanpa Japan"],
    Manufacturer.OPPAI: ["OPPAI"],
    Manufacturer.OPERA: ["OPERA", "Opera"],
    Manufacturer.PREMIUM_BEAUTY: ["プレミアム", "Premium Beauty", "PREMIUM", "Premium"],
    Manufacturer.ROOKIE: ["Rookie"],
    Manufacturer.S1: ["S1 NO.1 STYLE", "S1", "エスワン", "S1 No.1 Style", "エスワンナンバーワンスタイル"],  # (fork)
    Manufacturer.TAMEIKEGORO: ["溜池ゴロー", "溜池五郎", "溜池GORO", "Tameikegoro", "TAMEIKE"],
    Manufacturer.TOSATSU: ["変態紳士倶楽部", "变态绅士俱乐部"],
    Manufacturer.V: ["ヴィ", "V"],
    Manufacturer.WANZ_FACTORY: ["ワンズファクトリー", "Wanz Factory"],
}


def _build_series_index() -> dict[str, Manufacturer]:
    index: dict[str, Manufacturer] = {}
    for maker, prefixes in MANUFACTURER_SERIES.items():
        for prefix in prefixes:
            index[prefix] = maker
    return index


def _build_alias_index() -> dict[str, Manufacturer]:
    index: dict[str, Manufacturer] = {}
    for maker, aliases in MANUFACTURER_ALIASES.items():
        for alias in aliases:
            key = alias.lower()
            if key not in index:
                index[key] = maker
    return index


def _script_of(char: str) -> str:
    """(fork) 字符的文字类别; 空格与符号返回空串."""
    if "\u3041" <= char <= "\u309f":
        return "hiragana"
    if "\u30a1" <= char <= "\u30fa" or "\u30fc" <= char <= "\u30ff" or "\uff66" <= char <= "\uff9f":
        return "katakana"
    if "\u3400" <= char <= "\u9fff":
        return "han"
    return "latin" if char.isalnum() else ""


def _contains_word(text: str, word: str) -> bool:
    """(fork) ``word`` 在 ``text`` 里独立出现: 两头不紧挨同类文字 (``bi`` 不算 ``hibino``, ``ヴィ`` 不算 ``ヴィーナス``).

    太短的词 (ASCII 不足 3 个字符、其它文字不足 2 个) 只认整名相同, 这里一律不算.
    """
    if len(word) < (3 if word.isascii() else 2):
        return False
    head, tail = _script_of(word[0]), _script_of(word[-1])
    for match in re.finditer(f"(?={re.escape(word)})", text):
        at, end = match.start(), match.start() + len(word)
        before = _script_of(text[at - 1]) if at else ""
        after = _script_of(text[end]) if end < len(text) else ""
        if not (head and before == head) and not (tail and after == tail):
            return True
    return False


_SERIES_TO_MAKER: dict[str, Manufacturer] = _build_series_index()
_ALIAS_TO_MAKER: dict[str, Manufacturer] = _build_alias_index()


def _extract_series_prefix(number: str) -> str:
    cleaned = number.replace("-", "").replace("_", "").lstrip("0123456789")
    match = re.match(r"^([a-zA-Z]+)", cleaned)
    return match.group(1).lower() if match else ""


#: 横版封面 → 竖版海报: 旧目录后缀 ``-pl`` / ``-ps``, 序号目录 ``_2`` / ``_1``.
#: 同一作品的图片目录只用其中一套命名, 按封面的实际后缀推导即可, 不探测另一套.
_COVER_POSTER_SUFFIXES: tuple[tuple[str, str], ...] = (("-pl.jpg", "-ps.jpg"), ("_2.jpg", "_1.jpg"))
#: 「无」的占位写法: 部分厂牌把空导演写成 ``---``, 当成人名落库就是错的.
_NO_VALUE = "---"


def _values_without_placeholder(values: list[str]) -> list[str]:
    """去掉空值占位: 占位不是字段值, 保留会变成名为 ``---`` 的导演."""
    return [value for value in values if value != _NO_VALUE]


def _poster_urls(thumb_url: str | None) -> list[str]:
    """详情页只引用横版封面, 竖版只能按命名推导; 哈希文件名的条目没有可推导地址."""
    if not thumb_url:
        return []
    for cover_suffix, poster_suffix in _COVER_POSTER_SUFFIXES:
        if thumb_url.endswith(cover_suffix):
            return [f"{thumb_url.removesuffix(cover_suffix)}{poster_suffix}"]
    return []


_SOFT_404_TITLE = re.compile(r"^\s*404\s*[|｜]")  # (fork)
_SOFT_404_TEXT = "お探しのページは、移動または削除された可能性があります"


def is_soft_404(text: str) -> bool:
    """集团官网 CMS 对不存在 / 已撤下的作品返回 200 的「404」页: ``<title>404 | …`` 且正文是「お探しのページは…」.

    两者同时满足才算, 免得作品标题恰好以 404 开头的详情页被误判 (详情页总带「品番」栏).
    """
    html = Selector(text=text)
    title = (html.xpath("//title/text()").get() or "").strip()
    if not _SOFT_404_TITLE.match(title):
        return False
    if html.xpath('//div[@class="th"][contains(text(),"品番")]'):
        return False
    return _SOFT_404_TEXT in " ".join(html.xpath("//body//text()").getall())


class OfficialCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.OFFICIAL,
            studio_official=True,  # (fork)
            base_url="",
            urls=[f"https://{d}" for d in MANUFACTURER_DOMAINS.values()],
            traits=frozenset({SourceTrait.NEEDS_PARTIAL}),
        )

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """集群没有总入口, 取一个厂牌站作代表.

        配了 ``official_routes`` 时取其中首个映射到的域: 用户可能只刮某几个集团, 探默认表首项会得出
        与其流量无关的结论. 结论只代表该域的可达性; 不同集团用各自的 CMS, 一个站可达不代表其它站可达.
        """
        configured = next(iter(self.config.official_routes.values()), None) if self.config else None
        domain = MANUFACTURER_DOMAINS[configured] if configured else next(iter(MANUFACTURER_DOMAINS.values()))
        return await probe_get(self.client.web_client, f"https://{domain}", cookies=self.cookies, headers=self.headers)

    @override  # (fork)
    def accepts(self, query: SearchQuery) -> bool:
        """能解析出制作商官网才查; 解析不出本来就不发请求, 在引擎处跳过省掉每部一条的 search miss 日志.

        解析依据含前序来源的制作商名, 所以官网在第二段 (``NEEDS_PARTIAL``) 判定, 第一段没有的信息不会误杀.
        """
        return self._resolve_domain(query, self.config) is not None

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        domain = self._resolve_domain(query, self.config)
        if not domain:
            return None

        number = query.number.upper().replace("-", "").lower()
        return f"https://{domain}/works/detail/{number}"

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url)
        if is_soft_404(text):  # (fork)
            # 官网撤下的旧作: 状态码 200 的「404」页, 是确定的「站内没有」, 不是解析失败 (Q45); 存档兜底据此放行.
            self.logger.info("official page not found (soft 404)", url=url)
            raise SourceError(FailureReason.NOT_FOUND, detail=url)
        result = self.parse_detail_page(text, url)
        if result is None:
            self.logger.warning("extract number failed", url=url)
        return result

    @classmethod  # (fork)
    def parse_detail_page(cls, text: str, url: str) -> MediaMetadata | None:
        """官网详情页 HTML → 元数据; 解析不出品番返回 ``None``. 网页存档里的同构旧页 (``wayback_official``) 共用."""
        html = Selector(text=text)

        number = cls._extract_number(html)
        if not number:
            return parse_legacy_page(text, url, cls._extract_studio(html))  # (fork) 旧版式按标签文字找值

        title = cls._extract_title(html)

        # 仅取作品信息表「女優」栏; 推荐作品区也有 /actress/detail/ 链接, 不允许用整页 XPath.
        actors: list[str] = []
        for column in html.xpath('//div[@class="th"][contains(text(),"女優")]/following-sibling::div[@class="td"]'):
            for cell in column.xpath('./div[@class="item"]') or [column]:  # 有的页面链接直接放在栏里
                # (fork) 站内没有演员页的人只写纯文字 (``<p>``), 没有链接.
                actors.extend(
                    extract_all_texts(cell, './/a[contains(@href,"/actress/detail/")]/text()')
                    or extract_all_texts(cell, "./p/text()")
                )
        actors = list(dict.fromkeys(actors))

        release = extract_text(
            html, '//div[@class="th"][contains(text(),"発売日")]/following-sibling::div[@class="td"]//a/text()'
        )

        runtime_text = extract_text(
            html, '//div[@class="th"][contains(text(),"収録時間")]/following-sibling::div[@class="td"]//p/text()'
        )
        runtime = cls._parse_minutes(runtime_text) if runtime_text else None  # (fork)

        tags = extract_all_texts(
            html,
            '//div[@class="th"][contains(text(),"ジャンル")]'
            '/following-sibling::div[@class="td"]'
            '//a[contains(@href,"/works/list/genre/")]/text()',
        )

        # 作品页 slider 首张是横版封面, 其余是剧照. 只有一张图的条目不走懒加载 (BeFree 的总集编),
        # 它把地址直接写在 img/@src 里, 缺这条回退就整部没有封面.
        slides = extract_all_texts(
            html, '//div[contains(@class,"p-slider")]//img[contains(@class,"swiper-lazy")]/@data-src'
        )
        if not slides:
            slides = extract_all_texts(html, '//div[contains(@class,"p-slider")]//img/@src')
        thumb_url = slides[0] if slides else None

        directors = _values_without_placeholder(
            extract_all_texts(
                html,
                '//div[@class="th"][normalize-space()="監督"]/following-sibling::div[@class="td"]//p/text()',
            )
        )

        # 正文用 <br> 分段, 只取第一个文本节点会截断; 空行与多余空白由聚合输出统一归一.
        plot = "\n".join(extract_all_texts(html, '//p[contains(@class,"p-workPage__text")]//text()'))

        series = extract_text(
            html, '//div[@class="th"][contains(text(),"シリーズ")]/following-sibling::div[@class="item"]//a/text()'
        )

        studio = cls._row_value(html, "メーカー") or cls._extract_studio(html)  # (fork)
        publisher = cls._row_value(html, "レーベル")

        return MediaMetadata(
            number=number,
            title=title or None,
            actors=film_actors(actors),
            studio=studio or None,
            publisher=publisher or None,  # (fork)
            release=release or None,
            release_physical=release or None,  # (fork)
            runtime=runtime,
            tags=tags,
            series=series or None,
            plot=plot or None,
            directors=directors,
            poster_urls=_poster_urls(thumb_url),
            thumb_urls=[thumb_url] if thumb_url else [],
            extrafanart=slides[1:],
            source_url=url,
        )

    def _resolve_domain(self, query: SearchQuery, config: SiteConfig | None = None) -> str | None:
        number = query.number.upper()

        routes: dict[str, Manufacturer] = {}
        if config and config.official_routes:
            routes = config.official_routes

        # 用户配置的番号前缀.
        for prefix, manufacturer in routes.items():
            if number.startswith(prefix.upper()):
                self.logger.debug(
                    "official route: user config matched", number=number, prefix=prefix, manufacturer=manufacturer
                )
                return MANUFACTURER_DOMAINS[manufacturer]

        # 系列前缀.
        series_prefix = _extract_series_prefix(number)
        maker = _SERIES_TO_MAKER.get(series_prefix)
        if maker:
            domain = MANUFACTURER_DOMAINS[maker]
            self.logger.debug(
                "official route: series prefix matched",
                number=number,
                prefix=series_prefix,
                maker=maker,
                domain=domain,
            )
            return domain

        # 前序 studio 别名.
        if query.partial_result and query.partial_result.studio:
            studio = query.partial_result.studio
            maker, matched_alias = self._resolve_by_studio(studio)
            if maker:
                domain = MANUFACTURER_DOMAINS[maker]
                self.logger.debug(
                    "official route: studio alias matched",
                    number=number,
                    studio=studio,
                    alias=matched_alias,
                    maker=maker,
                    domain=domain,
                )
                return domain

        self.logger.debug(
            "official route: no match",
            number=number,
            prefix=series_prefix,
            studio=(query.partial_result and query.partial_result.studio) or None,
        )
        return None

    @staticmethod
    def _resolve_by_series(number: str) -> Manufacturer | None:
        prefix = _extract_series_prefix(number)
        return _SERIES_TO_MAKER.get(prefix)

    @staticmethod
    def _resolve_by_studio(studio_name: str) -> tuple[Manufacturer | None, str | None]:
        key = studio_name.strip().lower()
        if key in _ALIAS_TO_MAKER:
            return _ALIAS_TO_MAKER[key], key
        # 子串互含: 别名在 studio 中, 或 studio 在别名中.
        for alias_lower, maker in _ALIAS_TO_MAKER.items():
            if _contains_word(key, alias_lower) or _contains_word(alias_lower, key):  # (fork) 只认独立出现
                return maker, alias_lower
        return None, None

    @staticmethod
    def _extract_number(html: Selector) -> str:
        # 品番栏: div.th + div.td > p > span(DVD/BD) + text; 号码在 span 之后.
        raw = (
            html.xpath(
                '//div[@class="th"][contains(text(),"品番")]/following-sibling::div[@class="td"]//p/text()'
            ).get()
            or ""
        ).strip()
        if not raw:
            return ""
        # number format: "SSIS960" (may have leading DVD/BD span text)
        match = re.search(r"([A-Z]+[\d]+)", raw)
        return match.group(1) if match else raw

    @staticmethod
    def _row_value(html: Selector, label: str) -> str:
        """(fork) 作品信息表「メーカー」「レーベル」栏的值: 在标题栏的兄弟节点里 (链接或文字), 后面常跟一个空的 ``div.td``."""
        cells = f'//div[@class="th"][normalize-space()="{label}"]/following-sibling::div'
        values = extract_all_texts(html, f"{cells}//a/text()") or extract_all_texts(html, f"{cells}//p/text()")
        return values[0] if values else ""

    @staticmethod
    def _extract_title(html: Selector) -> str:
        # (fork) 正文标题是全名; ``<title>`` 是站点缩短过的 (掐掉副标题与演员名), 只在没有正文标题时用.
        heading = "".join(html.xpath('//h2[contains(@class,"p-workPage__title")]//text()').getall())
        if heading := re.sub(r"\s*[\r\n]\s*", " ", heading).strip():
            return heading
        raw = (html.xpath("//title/text()").get() or "").strip()
        if " | " in raw:
            raw = raw.rsplit(" | ", 1)[0]
        return raw

    @staticmethod
    def _extract_studio(html: Selector) -> str | None:
        raw = (html.xpath("//title/text()").get() or "").strip()
        if " | " in raw:
            suffix = raw.rsplit(" | ", 1)[1]
            # title 后缀形如「…【S1 NO.1 STYLE (エスワン…)】公式サイト」; 取【】内主名称.
            match = re.search(r"【(.+?)】", suffix)
            if match:
                inner = match.group(1)
                return inner.split("(")[0].strip()
        return None

    @staticmethod
    def _parse_minutes(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None
