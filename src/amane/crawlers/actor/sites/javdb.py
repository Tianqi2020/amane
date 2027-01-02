"""中文别名是该站相对其它资料来源的独特字段."""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote, urljoin, urlsplit

from parsel import Selector

from amane.concurrency.priority import bind_task_priority, task_priority
from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.parsing.actor_name import strip_uncensored_marker
from amane.plugins.models import SourceCapability
from amane.utils.film_page_date import film_entries  # (fork)

from ...base import CrawlerProfile, note_search_page_ok
from ...parsing import extract_text, is_same_name, normalize_name
from ...queue_clock import current_queue_clock
from ...sites.javdb import JAVDB_LOGIN_PROBE, reject_login_page
from ..base import ActorCrawler
from ..film_numbers import expand_listed_numbers  # (fork)
from ..models import ActorMetadata

_ACTOR_PATH_RE = re.compile(r"^/actors/([A-Za-z0-9]+)/?$")
_ACTOR_INDEX_SLUGS = frozenset({"censored", "uncensored", "western"})
_BG_URL_RE = re.compile(r"url\(\s*['\"]?(https?://[^)'\"]+)['\"]?\s*\)", re.IGNORECASE)
_PLACEHOLDER_AVATAR_RE = re.compile(r"actor_unknow", re.IGNORECASE)
# 影片数标注随语言变化; 可能写入 aliases.
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FILM_COUNT_RE = re.compile(r"\d+\s*(?:部影片|movie\(s\))", re.IGNORECASE)
_GENDER_TOKENS: dict[str, ActorGender] = {
    "男優": ActorGender.MALE,
    "男优": ActorGender.MALE,
    # 无 locale cookie 时按 Accept-Language 返回英文页, 性别标注为英文.
    "Male": ActorGender.MALE,
    "女優": ActorGender.FEMALE,
    "女优": ActorGender.FEMALE,
    "Female": ActorGender.FEMALE,
}

_AFTER_SEARCH: ContextVar[bool] = ContextVar("javdb_actor_after_search", default=False)
_FALLBACK_INTERVAL = 30.0
"""(fork, Q230) 没配限速时按这个间隔算 (站点默认值是 10 秒加 0 到 20 秒随机)."""


class JavDBActorCrawler(ActorCrawler):
    accepts_known_url = True  # (fork, Q230) 排队放弃后的补抓任务带搜索到的详情页网址, 直接取页

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVDB,
            base_url="https://javdb.com",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE, ActorGender.MALE}),
            # 与影片来源同一份登录探测: 配了 cookie 却见未登录标记时 HttpClient 警告一次.
            login_probe=JAVDB_LOGIN_PROBE,
        )

    async def _search(self, name: str) -> str | None:
        q = quote(name)
        search_url = f"{self.base_url}/search?q={q}&f=actor&locale=zh"
        text = await self.client.get_html(search_url, cookies=self.cookies)
        html = Selector(text=text)
        reject_login_page(html, url=search_url, page="search")
        note_search_page_ok(self.client)
        # 精确命中偶发落到详情页.
        if html.css("span.actor-section-name").get():
            detail = extract_text(html, '//link[@rel="canonical"]/@href')
            return detail or None
        if not html.css("#actors, .actors, .actor-box"):  # (fork) 没有结果容器: 认不出的页面, 不当「站内没有」
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=search_url, detail="unrecognized_page")
        return pick_javdb_actor_search_hit(html, name, base_url=self.base_url)

    @contextmanager
    def after_search(self) -> Generator[None]:
        """(fork, Q230) 搜索刚命中: 详情页 (及作品表翻页) 在限速门前排到同级任务前面 (仍在用户手动任务之后), 每个请求允许
        再排两个间隔 (一个给正占着并发名额的请求, 一个给自己), 不按演员刮削的排队上限放弃. 请求间隔与每小时预算照旧."""
        token = _AFTER_SEARCH.set(True)
        try:
            with bind_task_priority(task_priority.get() + 1):
                yield
        finally:
            _AFTER_SEARCH.reset(token)

    async def _page(self, url: str) -> str:
        clock = current_queue_clock()
        if clock is not None and _AFTER_SEARCH.get():
            config = self.config
            interval = (
                1 / config.rate_limit + config.jitter_seconds
                if config is not None and config.rate_limit
                else _FALLBACK_INTERVAL
            )
            clock.allow(2 * interval + 5)
        return await self.client.get_html(url, cookies=self.cookies)

    async def _scrape(self, url: str) -> ActorMetadata | None:
        text = await self._page(url)
        reject_login_page(Selector(text=text), url=url)
        first = parse_javdb_actor_detail(text, page_url=url, base_url=self.base_url)

        async def load(page: str) -> str:
            more = await self._page(page)
            reject_login_page(Selector(text=more), url=page)
            return more

        return await self._more_film_pages(
            first,
            text,
            url,
            next_xpath='(//a[contains(@class,"pagination-next")]/@href)[1]',
            load=load,
            parse=lambda body, page: parse_javdb_actor_detail(body, page_url=page, base_url=self.base_url),
        )


def pick_javdb_actor_search_hit(html: Selector, name: str, *, base_url: str) -> str | None:
    """精确匹配 canonical 名或 title 别名 (大小写不敏感). 不允许回退首条, 避免子串误伤."""
    for box in html.xpath('//div[contains(@class,"actor-box")]//a[@href]'):
        href = extract_text(box, "@href")
        actor_id = _actor_id_from_href(href)
        if not actor_id:
            continue
        canonical = normalize_name(extract_text(box, ".//strong/text()") or extract_text(box, "string(.//strong)"))
        aliases = _split_names(extract_text(box, "@title"))
        if any(is_same_name(n, name) for n in [canonical, *aliases]):
            return urljoin(base_url + "/", href)
    return None


def parse_javdb_actor_detail(html_text: str, *, page_url: str, base_url: str) -> ActorMetadata | None:
    html = Selector(text=html_text)
    raw_names = extract_text(html, "string(//span[contains(@class,'actor-section-name')])")
    names = _split_names(raw_names)
    if not names:
        return None
    name, extra = names[0], names[1:]

    aliases: list[str] = list(extra)
    gender: ActorGender | None = None
    for meta in html.xpath("//span[contains(@class,'section-meta')]"):
        raw = extract_text(meta, "string(.)")
        for token in _split_names(raw):
            if token in _GENDER_TOKENS:
                gender = _GENDER_TOKENS[token]
                continue
            if _FILM_COUNT_RE.search(token):
                continue
            aliases.append(token)
    if gender is None:
        # 详情页只为男优标注性别; 女优无标记, 未标注默认女.
        gender = ActorGender.FEMALE
    aliases = _dedupe_preserve([a for a in aliases if a != name])

    image_urls: list[str] = []
    style = extract_text(html, '//div[contains(@class,"actor-avatar")]//span[contains(@class,"avatar")]/@style')
    avatar = _background_image_url(style)
    if avatar and not _PLACEHOLDER_AVATAR_RE.search(avatar):
        image_urls.append(urljoin(base_url + "/", avatar))

    source = extract_text(html, '//link[@rel="canonical"]/@href') or page_url
    actor_id = _actor_id_from_href(urlsplit(source).path) or _actor_id_from_href(urlsplit(page_url).path)

    numbers = [
        n.upper()
        for n in dict.fromkeys(
            normalize_name(t) for t in html.xpath('//div[contains(@class,"video-title")]/strong/text()').getall()
        )
        if n
    ]
    dates = _DATE_RE.findall(" ".join(html.xpath('//div[@class="meta"]/text()').getall()))
    return ActorMetadata(
        name=name,
        aliases=aliases,
        gender=gender,
        image_urls=image_urls,
        source_url=source,
        provider_ids={"javdb": actor_id} if actor_id else {},
        film_numbers=numbers,
        film_entries=_film_entries(html),  # (fork)
        # 只有认出分页栏、且没有「下一頁」才算列全; 栏没匹配到 (页面改版) 不当作列全.
        films_complete=bool(html.xpath('//*[contains(@class,"pagination")]'))
        and not html.xpath('//a[contains(@class,"pagination-next")]'),
        films_oldest=min(dates) if dates else None,
    )


def _film_entries(html: Selector) -> dict[str, str]:
    """(fork) 每部作品的番号 -> 「日期 片名开头」."""
    works: list[tuple[str, str | None, str]] = []
    for box in html.xpath('//div[contains(@class,"video-title")]'):
        number = normalize_name(box.xpath("string(./strong)").get("")).upper()
        meta = " ".join(box.xpath('./following-sibling::div[@class="meta"][1]/text()').getall())
        day = _DATE_RE.search(meta)
        title = " ".join(box.xpath("./text()").getall()).strip()
        works.extend((n, day[0] if day else None, title) for n in expand_listed_numbers([number]))
    return film_entries(works)


def _split_names(raw: str) -> list[str]:
    if not raw:
        return []
    names: list[str] = []
    for part in re.split(r"[,，]", raw):
        name = strip_uncensored_marker(normalize_name(part))
        if name:
            names.append(name)
    return names


def _dedupe_preserve(values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _actor_id_from_href(href: str) -> str | None:
    if not href:
        return None
    path = urlsplit(href).path if "://" in href else href
    m = _ACTOR_PATH_RE.match(path)
    if not m:
        return None
    slug = m.group(1)
    if slug.lower() in _ACTOR_INDEX_SLUGS:
        return None
    return slug


def _background_image_url(style: str) -> str | None:
    if not style:
        return None
    m = _BG_URL_RE.search(style)
    return m.group(1) if m else None
