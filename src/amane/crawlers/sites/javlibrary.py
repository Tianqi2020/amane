import re
from collections.abc import Collection
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.errors import FailureReason, SourceError, classify_block
from ...utils.name_key import match_key
from ..base import (
    Crawler,
    CrawlerProfile,
    broken_detail_error,
    guard_site_access,
    login_seq,
    note_login_failure,
    with_account,
)
from ..http import capture_response
from ..login_form import LoginForm
from ..login_probe import SUSPENDED_MARKERS, SUSPENDED_UNTIL_PATTERN, LoginProbe
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import (
    extract_all_texts,
    extract_text,
    is_listed_number,
    leading_token,
    matching_number_indexes,
)

#: 登录探测 (「测试登录」用): 打开「我的帐号」页, 服务端对已登录给账号页、对未登录给登录页 (12-14 用真实应答核对过标题).
#: 不能用首页的登出链接作标记: 每页脚本里同时写着登入、登出两种链接, 按 cookie 决定显示哪个, 源码里永远都有 (12-14 查明, 曾致误报已登录).
#: 仍**不声明** ``login_cookie_names``: 不接入登录失效熔断 (认错会把正常刮削整站熔断), 只接入账号停用识别.
#: 站点配的 ``userid`` / ``session`` 说明它也是登录账号, 同样可能被停用, 所以请求预算与拟人节奏照样生效.
JAVLIBRARY_LOGIN_PROBE = LoginProbe(
    path="/cn/myaccount.php",
    logged_in_markers=("我的帐号 - JAVLibrary",),
    logged_out_markers=("登入 - JAVLibrary", 'type="password"'),
    suspended_markers=SUSPENDED_MARKERS,
    suspended_until_pattern=SUSPENDED_UNTIL_PATTERN,
    # 用户写的内容: 详情页的评论与短评区. 精确选择器, 依据公开页面结构推断, 没有对着真实页面核对 (同 javdb: 以后用留存的原始页补夹具).
    user_content_selectors=("#video_comments", "#video_reviews", ".comment"),
)

#: 登录页 (有 Cloudflare 人机验证, 程序不能后台登录): 选择器依据公开页面的常见结构, 未用真实页面核对.
JAVLIBRARY_LOGIN_FORM = LoginForm(
    path="/cn/login.php",
    username_selector="#userid",
    password_selector="#password",
    remember_selector="#rememberme",
    submit_selector="#btn_login",
    # 表单里的「视觉验证」(按图选物件, 2026-12 用真实登录页核对): 空着提交会弹「请选择视觉验证」类提示.
    human_check_selector="#verification",
    success_cookie_names=("userid", "session"),
)

_NO_RESULT = "搜寻没有结果"
"""(fork) 检索没有命中时页面上的话."""
_GENRE_CODE = re.compile(r"[?&]g=([0-9A-Za-z]+)")
#: 详情页脚本里的写接口影片 id (``var $ajaxid = "585446";``); 与 URL 里的站内编号 (``?v=javmembxy4``) 不是一回事.
_AJAX_ID = re.compile(r'var\s+\$ajaxid\s*=\s*"(\d+)"')


def parse_ajax_id(text: str) -> str | None:
    """页面脚本里的写接口影片 id; 页面没有 (被拦截页、改版) 返回 ``None``. JavLibrary 状态同步 (``javlibrary_sync``) 共用."""
    match = _AJAX_ID.search(text)
    return match.group(1) if match else None


_DETAIL_PAGE_KEEP = 8
"""留着的检索时已取到的详情页最多几份 (取走即删, 防没被用到的堆积)."""


#: (fork, Q563) 演员作品表最多翻几页 (每页 20 部).
STAR_WORKS_MAX_PAGES = 5


@dataclass(frozen=True, slots=True)
class StarWorks:
    """(fork, Q563) 演员页的作品表."""

    url: str
    numbers: tuple[str, ...]
    complete: bool
    """翻到了最后一页."""

    @property
    def person_id(self) -> str:
        """站内演员编号 (网址里的 ``s=``)."""
        return parse_qs(urlsplit(self.url).query).get("s", [""])[0]


def parse_star_link(text: str, names: Collection[str]) -> str | None:
    """(fork, Q563) 详情页出演者里名字对得上的那一位的演员页链接 (相对地址)."""
    wanted = {match_key(name) for name in names} - {""}
    for link in Selector(text=text).xpath('//span[@class="cast"]/span[@class="star"]/a'):
        if match_key(link.xpath("string()").get() or "") in wanted:
            return link.xpath("@href").get()
    return None


def parse_star_page(text: str) -> tuple[list[str], str | None]:
    """(fork, Q563) 演员页: (番号, 下一页链接)."""
    html = Selector(text=text)
    numbers = [extract_text(item, './/div[@class="id"]/text()') for item in html.xpath('//div[@class="video"]')]
    return [n for n in numbers if n], html.xpath('//a[contains(@class, "next")]/@href').get()


class JavLibraryCrawler(Crawler):
    async def star_works(self, number: str, names: Collection[str]) -> StarWorks | None:
        """(fork, Q563) 只读: 从本片详情页认出这位演员, 取她的作品表. 没有这部片 / 名单上认不出她返回 ``None``."""
        return await with_account(self, lambda: self._star_works_guarded(number, names))

    async def _star_works_guarded(self, number: str, names: Collection[str]) -> StarWorks | None:
        probe = guard_site_access(self.client, self.base_url)
        seq = login_seq(self.client)
        try:
            return await self._star_works(number, names)
        except SourceError as exc:
            note_login_failure(self.client, exc, seq)
            raise
        finally:
            if probe:
                self.client.end_probe()

    async def _star_works(self, number: str, names: Collection[str]) -> StarWorks | None:
        urls = await self._search_all(SearchQuery(number=number))
        for detail_url in urls:
            text = self._detail_pages.pop(detail_url, None) or await self.client.get_html(detail_url)
            if not (href := parse_star_link(text, names)):
                continue
            # mode=2: 全部作品 (缺省只列有评论的)
            first = page_url = urljoin(detail_url, href) + "&mode=2"
            numbers: list[str] = []
            for _ in range(STAR_WORKS_MAX_PAGES):
                page = await self.client.get_html(page_url)
                found, more = parse_star_page(page)
                if not found:  # 作品表至少有本片: 一部都解析不出是出错页 / 改版
                    raise SourceError(
                        classify_block(page) or FailureReason.EMPTY_RESPONSE, detail="演员页没有作品", url=page_url
                    )
                numbers += found
                if not more:
                    return StarWorks(first, tuple(dict.fromkeys(numbers)), True)
                page_url = urljoin(page_url, more)
            return StarWorks(first, tuple(dict.fromkeys(numbers)), False)
        return None

    @property
    def _detail_pages(self) -> dict[str, str]:
        pages: dict[str, str] | None = vars(self).get("_detail_pages_store")
        if pages is None:
            pages = {}
            setattr(self, "_detail_pages_store", pages)  # noqa: B010
        return pages

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVLIBRARY,
            base_url="https://www.javlibrary.com",
            login_probe=JAVLIBRARY_LOGIN_PROBE,
            login_form=JAVLIBRARY_LOGIN_FORM,
            needs_browser=True,
            # 按需抓取 (``SiteConfig.on_demand``, javlibrary 默认开) 时第三段能补的字段: 本站解析得出的 (没有系列 / 简介 / 剧照 / 竖版封面).
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.ACTORS,
                    MetadataField.DIRECTORS,
                    MetadataField.TAGS,
                    MetadataField.RELEASE,
                    MetadataField.RUNTIME,
                    MetadataField.PUBLISHER,
                    MetadataField.STUDIO,
                    MetadataField.THUMB_URLS,
                }
            ),
        )

    picks_by_file_evidence = True

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = await self._search_all(query, options)
        return urls[0] if urls else None

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str]:
        """站内唯一命中时检索直接跳到详情页; 否则是结果列表: 番号对得上的条目全部返回 (同号的几部片), 都对不上时当没找到."""
        number = query.number
        url = f"{self.base_url}/cn/vl_searchbyid.php?keyword={number}"
        text = await self.client.get_html(url)
        html = Selector(text=text)

        # 站内唯一命中时检索地址直接 302 到详情页, 页面上没有结果列表: 详情页本身就是答案,
        # 按 品番 确认后取它的规范地址. 相近番号同样会被重定向, 因此不能直接采用.
        if not html.xpath('//div[@class="video"]'):
            detail_number = extract_text(html, '//div[@id="video_id"]//td[@class="text"]/text()')
            canonical = html.xpath('//link[@rel="canonical"]/@href').get()
            if canonical and is_listed_number(detail_number, number):
                detail_url = urljoin(url, canonical)
                self._detail_pages[detail_url] = text  # 检索已经取到详情页: ``_scrape`` 直接用, 不再请求一次
                while len(self._detail_pages) > _DETAIL_PAGE_KEEP:
                    self._detail_pages.pop(next(iter(self._detail_pages)))
                return [detail_url]
            # (fork) 只有站点明说没有结果、或完整地给了另一个番号的详情页才算「没有」; 半截页 / 出错页按暂时失败, 会再试.
            if _NO_RESULT in text or (detail_number and canonical):
                return []
            raise SourceError(
                classify_block(text) or FailureReason.EMPTY_RESPONSE, detail="检索页不完整或是出错页", url=url
            )

        # 每个结果只有一个带 href 的链接, 其余 "我想要" 之类没有 href;
        # 链接相对检索页的 /cn/ 目录, 必须按检索 URL 解析, 按基址解析会落到 404.
        entries: list[tuple[str, str]] = []
        for item in html.xpath('//div[@class="video"]'):
            href = item.xpath(".//a[@href]/@href").get()
            if not href:
                continue
            title = item.xpath(".//a[@href]/@title").get() or ""
            listed = extract_text(item, './/div[@class="id"]/text()') or leading_token(title)
            entries.append((listed, urljoin(url, href)))

        matched = matching_number_indexes([listed for listed, _ in entries], number)
        return list(dict.fromkeys(entries[i][1] for i in matched))

    async def _scrape_hit(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._scrape(url, options, from_search=True)

    async def _scrape(
        self, url: str, options: FetchOptions | None = None, *, from_search: bool = False
    ) -> MediaMetadata | None:
        # 站内唯一命中时检索直接给了详情页 (``_search_all``): 用它, 省一次请求 (站点预算按小时算, 每部片原来要 4~6 次)
        text = self._detail_pages.pop(url, None)
        if text is None:
            text = await self.client.get_html(url)
        else:  # 详情阶段的页面截取 (留存详情页原文供状态同步取 ajax_id) 照旧收到这一份
            capture_response(
                method="GET", url=url, http_status=None, content_type="text/html", body=text.encode("utf-8")
            )
        html = Selector(text=text)

        number = extract_text(html, '//div[@id="video_id"]//td[@class="text"]/text()')
        if not number:
            # (fork) 搜索命中了但详情页没有番号 (半截页 / 出错页) 是暂时失败, 会再试; 已知地址与指定网址照旧返回 None.
            if from_search:
                raise broken_detail_error(text, url)
            return None

        title = extract_text(html, '//h3[contains(@class, "post-title")]/a/text()')
        release = extract_text(html, '//div[@id="video_date"]//td[@class="text"]/text()')
        runtime_str = extract_text(html, '//div[@id="video_length"]//td/span[@class="text"]/text()')
        runtime = self._parse_runtime(runtime_str)
        director = extract_text(html, '//div[@id="video_director"]//td[@class="text"]//a/text()')
        studio = extract_text(html, '//div[@id="video_maker"]//td[@class="text"]//a/text()')
        publisher = extract_text(html, '//div[@id="video_label"]//td[@class="text"]//a/text()')
        actors = extract_all_texts(html, '//span[@class="cast"]/span[@class="star"]/a/text()')
        tags = extract_all_texts(html, '//div[@id="video_genres"]//td[@class="text"]/span[@class="genre"]/a/text()')
        genre_codes = self._parse_genre_codes(html)
        cover = extract_text(html, '//img[@id="video_jacket_img"]/@src')
        score = self._parse_score(extract_text(html, '//span[@class="score"]/text()'))

        directors = [director] if director else []

        return MediaMetadata(
            number=number,
            title=title or None,
            actors=film_actors(actors),
            studio=studio or None,
            publisher=publisher or None,
            release=release or None,
            release_physical=release or None,
            runtime=runtime,
            tags=tags,
            genre_codes=genre_codes,
            ajax_id=parse_ajax_id(text),
            directors=directors,
            thumb_urls=[cover] if cover else [],
            score=score,
            # 站内评分是十分制, 与聚合口径一致.
            score_max=10.0,
            source_url=url,
        )

    @staticmethod
    def _parse_genre_codes(html: Selector) -> list[list[str]]:
        """作品页类别链接 ``vl_genre.php?g=<代码>`` 的 (代码, 名字); 同代码只留一次."""
        out: dict[str, str] = {}
        for link in html.xpath('//div[@id="video_genres"]//span[@class="genre"]/a'):
            match = _GENRE_CODE.search(link.xpath("@href").get() or "")
            name = (link.xpath("text()").get() or "").strip()
            if match and name:
                out.setdefault(match.group(1), name)
        return [[code, name] for code, name in out.items()]

    @staticmethod
    def _parse_runtime(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _parse_score(text: str) -> float | None:
        if not text:
            return None
        match = re.search(r"\(([\d.]+)\)", text)
        return float(match.group(1)) if match else None
