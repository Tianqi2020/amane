import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urljoin

from parsel import Selector

from ...enums import SiteName
from ...parsing.placeholder import is_single_latin_letter
from ..base import Crawler, CrawlerProfile, broken_detail_error
from ..http import RequestError
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text, number_variants, select_number_index

_COVER_PATH_RE = re.compile(r"/(?P<root>pics|imgs)/cover/(?P<stem>[^/]+?)(?:_b)?\.jpg$")
# 海报与封面各有两个根, 必须同根对应: 有码在 ``/pics/``, 无码在 ``/imgs/`` (海报目录是复数 ``thumbs``).
_POSTER_ROOTS: dict[str, str] = {"pics": "/pics/thumb/", "imgs": "/imgs/thumbs/"}


def poster_url_for(base_url: str, cover: str | None) -> str | None:
    """封面地址 → 竖版海报.

    跨根推导会得到另一部作品的海报且照样 200 (短码命名空间重叠), 因此根认不出时返回 ``None``, 不回退.
    """
    path = cover.split("?", 1)[0] if cover else ""
    match = _COVER_PATH_RE.search(path)
    if match is None:
        return None
    return urljoin(base_url, f"{_POSTER_ROOTS[match.group('root')]}{match.group('stem')}.jpg")


_STRICT: ContextVar[bool] = ContextVar("javbus_strict_miss", default=False)


@contextmanager
def strict_miss() -> Generator[None]:
    """(fork) 块内只有明确的「没有」(404、结果里没有这个番号) 才返回 ``None``: 认不出结构的检索页、缺标题或識別碼的详情页
    按被拦原因或残缺页抛出. 影片刮削不用, 那里照旧当没查到."""
    token = _STRICT.set(True)
    try:
        yield
    finally:
        _STRICT.reset(token)


class JavBusCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVBUS,
            base_url="https://www.javbus.com",
            # (fork) ``existmag=all``: 检索结果连没有磁链的条目也列出. 不带时站点只列有磁链的, 同号的另一部片常被藏起来
            # (SKSK-003 / BUG-023 只剩 2013 / 2008 年的旧片, 文件是 2019 / 2018 年的那部).
            cookies={"dv": "1", "existmag": "all"},
            headers={"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6"},
            same_origin_referer=True,
        )

    picks_by_file_evidence = True  # (fork)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = await self._search_all(query, options)  # (fork)
        return urls[0] if urls else None

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str]:
        """站内地址与检索词只写去掉开头数字段的番号, 因此按 ``number_variants`` 逐个形态尝试; 取第一个有结果的形态的全部同号条目."""
        last_error: RequestError | None = None
        for number in number_variants(query.number):
            try:
                urls = await self._search_number(number, query.number)  # (fork)
            except RequestError as exc:
                last_error = exc
                continue
            if urls:  # (fork)
                return urls
        if last_error is not None:
            raise last_error
        return []  # (fork)

    async def _search_number(self, number: str, query_number: str) -> list[str]:  # (fork)
        # 先尝试直接访问详情页. 同号有好几部片时站点给每部另起 ``番号_日期`` 的地址, 直达地址多半 404, 回退检索时全部列出.
        direct_url = f"{self.base_url}/{number}"
        try:
            text = await self.client.get_html(direct_url, cookies=self.cookies, headers=self.headers)
        except RequestError:
            text = None
        if text and "movie-box" in text:
            html = Selector(text=text)
            title = extract_text(html, "//h3/text()")
            if title:
                return [direct_url]  # (fork)

        # 未命中则回退搜索. 站内检索为模糊匹配, 会返回番号相近的条目, 因此逐条比对结果 <date> 中的
        # 番号, 不取首条.
        search_url = f"{self.base_url}/search/{number}&type=&parent=ce"
        try:
            text = await self.client.get_html(search_url, cookies=self.cookies, headers=self.headers)
        except RequestError as exc:
            # 检索词一条也匹配不上时站点直接 404, 与直达 404 同义, 判无此番号; 其余失败照旧上报.
            if exc.http_status != 404:
                raise
            return []  # (fork)
        html = Selector(text=text)
        candidates = [
            (urljoin(self.base_url, href), found)
            for item in html.xpath("//a[@class='movie-box']")
            if (href := item.xpath("./@href").get())
            and (found := extract_text(item, "div[@class='photo-info']//date[1]/text()"))
        ]
        if not candidates and _STRICT.get():  # (fork) 真没有时站点回 404
            raise broken_detail_error(text, search_url)
        index = select_number_index([found for _, found in candidates], query_number)
        if index is None:  # (fork)
            return []
        # 与选中条目同一个番号写法的全部条目 (同号的另一部片), 站内排序.
        same = [url for url, found in candidates if select_number_index([found], candidates[index][1]) is not None]
        return list(dict.fromkeys([candidates[index][0], *same]))

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=self.cookies, headers=self.headers)
        html = Selector(text=text)

        title = extract_text(html, "//h3/text()")
        if not title:
            return self._unreadable(text, url)  # (fork)

        number = extract_text(
            html, '//span[@class="header"][contains(text(), "識別碼:")]/following-sibling::span/text()'
        )
        if not number:
            return self._unreadable(text, url)  # (fork)

        actors = extract_all_texts(html, '//div[@class="star-name"]/a/text()')

        cover = extract_text(html, '//a[@class="bigImage"]/@href')
        thumb_url = urljoin(url, cover) if cover else None

        poster_url = poster_url_for(self.base_url, cover)

        release_raw = extract_text(html, '//span[@class="header"][contains(text(), "發行日期:")]/parent::p/text()')
        release = release_raw.strip() if release_raw else None

        runtime_raw = extract_text(html, '//span[@class="header"][contains(text(), "長度:")]/parent::p/text()')
        runtime = self._parse_runtime(runtime_raw)

        studio = extract_text(html, '//a[contains(@href, "/studio/")]/text()')
        publisher = extract_text(html, '//a[contains(@href, "/label/")]/text()')
        director = extract_text(html, '//a[contains(@href, "/director/")]/text()')
        directors = [director] if director else []
        series = extract_text(html, '//a[contains(@href, "/series/")]/text()')
        tags = extract_all_texts(html, '//span[@class="genre"]/label/a[contains(@href, "/genre/")]/text()')
        extrafanart = extract_all_texts(html, "//div[@id='sample-waterfall']/a/@href")
        extrafanart = [urljoin(url, u) for u in extrafanart]

        return MediaMetadata(
            number=number,
            title=title,
            actors=film_actors(actors),
            studio=studio or None,
            publisher=publisher or None,
            release=release,
            runtime=runtime,
            tags=tags,
            series=None  # (fork)
            if is_single_latin_letter(series)
            else (series or None),  # 单字母系列名是 javbus 的占位 (NHDTB-702 的 ``B``)
            directors=directors,
            poster_urls=[poster_url] if poster_url else [],
            thumb_urls=[thumb_url] if thumb_url else [],
            extrafanart=extrafanart,
            source_url=url,
            external_id=url,
        )

    @staticmethod
    def _unreadable(text: str, url: str) -> None:
        if _STRICT.get():  # (fork)
            raise broken_detail_error(text, url)

    @staticmethod
    def _parse_runtime(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None
