"""JAV Database (javdatabase.com) 演员页: 资料来源 (生日 / 三围 / 日文名 / 作品番号), 与影片兜底来源 ``javdatabase`` 同一 ``SiteName``.

演员页地址 ``/idols/<罗马字小写连字符>/`` (西洋姓名序, 例 ``/idols/yua-mikami/``), 同名另一人带后缀 (推测 ``-2``, 未实测); 不存在返回 404.
页面 ``h1.idol-name`` 是「Yua Mikami - JAV Profile」, 资料行是 ``<b>DOB:</b>`` / ``<b>Measurements:</b> 85-57-88`` / ``<b>Cup:</b>`` /
``<b>Height:</b> 159 cm`` / ``<b>JP:</b> 三上悠亜`` (没有该行时只有罗马字名), 未知项写 ``?``. 作品卡片 ``/movies/<番号>/`` 带发售日,
每页约 18 张 (第一页是最新的), 标题 ``<h4>… Censored JAV Movies (N)</h4>`` 给总数.

站内检索 ``/?s=`` 只认罗马字 (实测日文名 ``三上悠亜`` 查不到任何东西, 日文写法只出现在演员页里), 所以:

- 查找名含日文 / 非罗马字时**不发请求**直接返回 ``None`` (站点无从按日文名定位); 罗马字名 (任一姓名序) 才查.
- 先按名字拼地址直取演员页 (原序、再 2 词名的反序), 都 404 再用检索结果里的演员卡片找; 取到的页面 ``h1`` 名字必须与查找名按词集相等才算命中,
  检索里同名卡片多于一张不能确定是谁, 返回 ``None``; (fork) 直取命中也查一次检索,
  检索里另有同名的别的 slug 时同样返回 ``None``.

头像不做: 页面总给出 ``/idolimages/full/<slug>.webp``, 但没有头像的演员该地址会 302 到站点的通用占位图 ``unknown.webp`` (200), 无法在不额外
请求的前提下区分, 所以只声明 ``ACTOR_PROFILE``. 出道日 (``Debut``) ``ActorMetadata`` 没有对应字段, 出生地是英文, 都不取.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.plugins.models import SourceCapability
from amane.utils.dates import normalize_calendar_date

from ...base import CrawlerProfile
from ...host_gate import paced, site_interval
from ...parsing import normalize_name
from ..base import ActorCrawler
from ..models import ActorMetadata

HOST = "www.javdatabase.com"
MIN_INTERVAL = 5.0
"""同一主机相邻请求的最小间隔 (秒); 与影片兜底来源共用主机门."""
MAX_REQUESTS = 4
"""一次查找最多发的请求数 (直取 2 次 + 检索 1 次 + 检索命中后的演员页 1 次; 直取命中时用检索核同名)."""

_LATIN_NAME = re.compile(r"^[A-Za-z][A-Za-z .'’-]*$")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SIZE = re.compile(r"(\d{2,3})\s*-\s*(\d{2,3})\s*-\s*(\d{2,3})")
_COUNT = re.compile(r"\((\d+)\)")
_NAME_SUFFIX = re.compile(r"(?:^|\s+)[-–—|].*$|[\s\-–—|]+$")
"""标题里名字后面的「 - JAV Profile」一类后缀 (空白后接破折号起到末尾), 以及只剩的尾部破折号; 名字内部不带空白的连字符不动."""

_SITE_PAGE_MARKERS = ('class="site-main"', "facetwp-template", "idol-name")
"""(fork) 站点正常页面 (演员页、检索页含无结果) 的结构标记, 依据 ``tests/crawlers/fixtures/javdatabase`` 的真实应答."""


def name_tokens(name: str) -> tuple[str, ...]:
    """罗马字名的词集 (小写、去标点、排序): 姓名序不同的写法同键."""
    words = re.findall(r"[a-z0-9]+", normalize_name(name).casefold())
    return tuple(sorted(words))


def slug_of(words: list[str]) -> str:
    return "-".join(words)


def slug_candidates(name: str) -> list[str]:
    """罗马字名 → 演员页 slug 候选: 原序, 两个词时再加反序."""
    words = re.findall(r"[a-z0-9]+", normalize_name(name).casefold())
    if not words:
        return []
    out = [slug_of(words)]
    if len(words) == 2:
        out.append(slug_of(words[::-1]))
    return out


def _profile_text(html: Selector) -> str:
    """资料区 (``h1.idol-name`` 所在块) 的文本, 节点之间以空格相接."""
    block = html.xpath('//h1[contains(@class,"idol-name")]/parent::div')
    return " ".join(" ".join(block[0].xpath(".//text()").getall()).split()) if block else ""


def _jp_name(html: Selector) -> str:
    """``<b>JP:</b> 日文名 <br>`` 的日文名; 没有该行为空."""
    text = html.xpath('//b[normalize-space()="JP:"][1]/following-sibling::text()[1]').get()
    return " ".join((text or "").split())


def parse_idol_page(text: str, url: str, slug: str) -> ActorMetadata | None:
    """演员页 → 档案; 不是演员页 (没有 ``h1.idol-name``) 返回 ``None``. 第一页作品列表只含站点分页中的第一页."""
    html = Selector(text=text)
    heading = " ".join(html.xpath('//h1[contains(@class,"idol-name")]//text()').getall()).strip()
    romaji = _NAME_SUFFIX.sub("", heading).strip()
    if not romaji:
        return None
    text = _profile_text(html)
    jp = _jp_name(html)
    size = _SIZE.search(text.partition("Measurements:")[2])
    height = re.match(r"\s*(\d+)\s*cm", text.partition("Height:")[2])
    cup = re.match(r"\s*([A-Za-z]{1,2})\b", text.partition("Cup:")[2])
    dob = _DATE.match(text.partition("DOB:")[2].strip())
    numbers, oldest = _films(html)
    complete = _films_complete(html, len(numbers))
    return ActorMetadata(
        name=jp or romaji,
        aliases=[romaji] if jp else [],
        gender=ActorGender.FEMALE,
        birthday=normalize_calendar_date(dob.group()) if dob else None,
        height=int(height.group(1)) if height else None,
        bust=int(size.group(1)) if size else None,
        waist=int(size.group(2)) if size else None,
        hip=int(size.group(3)) if size else None,
        cup=cup.group(1).upper() if cup else None,
        provider_ids={"javdatabase": slug},
        source_url=url,
        film_numbers=numbers,
        films_complete=complete,
        films_oldest=oldest,
    )


def _films(html: Selector) -> tuple[list[str], str | None]:
    """作品卡片 (站内 ``/movies/`` 链接; 广告卡片链接是外站, 不收): 番号 (大写, 去重保序) 与留下的作品里最早的发售日."""
    numbers: dict[str, str | None] = {}
    for card in html.xpath('//div[contains(@class,"facetwp-template")]//div[contains(@class,"card-body")]'):
        link = card.xpath('.//p[contains(@class,"pcard")]/a[contains(@href,"/movies/")]')
        if not link:
            continue
        number = " ".join(link[0].xpath(".//text()").getall()).strip().upper()
        if not number:
            continue
        day = _DATE.search(" ".join(card.xpath('.//div[contains(@class,"mt-auto")]//text()').getall()))
        numbers.setdefault(number, day.group() if day else None)
    dates = [d for d in numbers.values() if d]
    return list(numbers), (min(dates) if dates else None)


def _films_complete(html: Selector, found: int) -> bool:
    """页面没有「下一页」且列出的数量不少于标题里的有码作品总数才算列全."""
    if html.xpath('//a[@aria-label="Next Page"]'):
        return False
    heading = " ".join(
        html.xpath('//h4[contains(., "Censored JAV Movies") and not(contains(., "Uncensored"))]//text()').getall()
    )
    match = _COUNT.search(heading)
    return bool(match) and found >= int(match.group(1))


def idol_cards(text: str, base_url: str) -> list[tuple[str, str]]:
    """检索结果页里的演员卡片: ``(罗马字名, slug)``."""
    html = Selector(text=text)
    cards: list[tuple[str, str]] = []
    for link in html.xpath(
        '//div[contains(@class,"card-body")]//p[contains(@class,"pcard")]/a[contains(@href,"/idols/")]'
    ):
        href = link.attrib.get("href", "")
        slug = href.removeprefix(f"{base_url}/idols/").strip("/")
        name = " ".join(link.xpath(".//text()").getall()).strip()
        if name and slug and "/" not in slug:
            cards.append((name, slug))
    return cards


class JavDatabaseActorCrawler(ActorCrawler):
    needs_romaji_name = True  # (fork) 演员刮削处理追加 r18dev 罗马字名作为查找名
    fill_only = True  # (fork) 用户定: 排在现有来源之后, 只填空

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVDATABASE,
            base_url="https://www.javdatabase.com",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测 ``/idols/`` (演员页同一路径前缀的列表页), 而不是首页."""
        return await self.client.check(f"{self.base_url}/idols/", cookies=self.cookies, headers=self.headers)

    def request_key(self, name: str) -> str:
        tokens = name_tokens(name) if _LATIN_NAME.match(name.strip()) else ()
        return " ".join(tokens) or name.strip()

    async def _get(self, url: str) -> str | None:
        """取页; 404 是「站内没有」(``None``), 其它失败冒泡. (fork) 认不出的 200 页 (维护页 / 改版页) 也是失败."""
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
        if not any(marker in text for marker in _SITE_PAGE_MARKERS):
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail="unrecognized_page")
        return text

    async def _fetch(self, name: str) -> ActorMetadata | None:
        target = name.strip()
        if not _LATIN_NAME.match(target):
            return None  # 站点不按日文名检索, 不发请求
        wanted = name_tokens(target)
        if not wanted:
            return None
        spent = 0
        tried: set[str] = set()
        for slug in slug_candidates(target):
            if spent >= MAX_REQUESTS:
                break
            found = await self._page(slug, wanted)
            spent += 1
            tried.add(slug)
            if found is not None:
                # (fork) 直取命中还要核同名: 这个 slug 可能是同名的另一位占着
                return None if await self._shared_name(target, wanted, slug) else found
        return await self._by_search(target, wanted, tried, MAX_REQUESTS - spent)

    async def _page(self, slug: str, wanted: tuple[str, ...]) -> ActorMetadata | None:
        url = f"{self.base_url}/idols/{slug}/"
        text = await self._get(url)
        if text is None:
            return None
        meta = parse_idol_page(text, url, slug)
        if meta is None:
            return None
        names = [n for n in (meta.aliases or [meta.name or ""]) if n]
        return meta if any(name_tokens(n) == wanted for n in names) else None

    async def _search_slugs(self, target: str, wanted: tuple[str, ...]) -> set[str]:
        """(fork) 站内检索里与查找名同名的演员 slug."""
        text = await self._get(f"{self.base_url}/?s={quote(target)}")
        if text is None:
            return set()
        return {s for n, s in idol_cards(text, self.base_url) if name_tokens(n) == wanted}

    async def _shared_name(self, target: str, wanted: tuple[str, ...], slug: str) -> bool:
        """(fork) 除直取到的 ``slug`` 外站内还有同名的演员."""
        return bool(await self._search_slugs(target, wanted) - {slug})

    async def _by_search(
        self, target: str, wanted: tuple[str, ...], tried: set[str], budget: int
    ) -> ActorMetadata | None:
        if budget < 2:
            return None
        slugs = await self._search_slugs(target, wanted)
        if len(slugs) != 1:
            return None  # 没有、或同名多人: 查不准不回退首条
        [slug] = slugs
        if slug in tried:
            return None
        return await self._page(slug, wanted)
