import re
import time
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import structlog
from parsel import Selector

from ...enums import ActorGender, MetadataField, SiteName
from ...net.errors import RequestError, SourceError
from ..base import (
    Crawler,
    CrawlerProfile,
    broken_detail_error,
    guard_site_access,
    login_wall_error,
    note_search_page_ok,
    with_account,
)
from ..login_form import LoginForm
from ..login_probe import SUSPENDED_MARKERS, SUSPENDED_UNTIL_PATTERN, LoginProbe
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import extract_all_texts, extract_text, parse_western_number, select_number_index
from ..series_page import kept_series_works, note_series_page_failure, wants_series_page

logger = structlog.get_logger(__name__)  # (fork)


def _parse_actors(html: Selector) -> list[FilmActor]:
    # (fork)
    """演員栏: ``a.actor-female`` 为女优; 同栏无该 class 的 ``a`` 为男优.

    风险: 没有 ``actor-female`` 就一律记为男. 站点改版换了 class 名时, 整批演员会被标成男; 这里的男性标注是
    「只收女演员」判男的证据 (见 ``Repository.actor_gender_evidence``). 一个女性都没标的快照, 其男性标注不作数
    (``aggregate/actor_merge.py::film_gender_labels``), 女性证据也一票否决, 但部分改版 (如只改了男优的标记) 仍会误判.
    """
    container = html.xpath('//strong[contains(text(),"演員")]/following-sibling::span[contains(@class,"value")][1]')
    if not container:
        return []
    actors: list[FilmActor] = []
    for node in container[0].xpath("./a"):
        name = (node.xpath("string()").get() or "").strip()
        if not name:
            continue
        classes = (node.root.get("class") or "").split()
        gender = ActorGender.FEMALE if "actor-female" in classes else ActorGender.MALE
        actors.append(FilmActor(name=name, gender=gender))
    return actors


#: 评分文本里的人数: 中文 ``由1074人評價`` 与英文 ``by 1074 users`` 两种界面语言.
_SCORE_COUNT_PATTERN = re.compile(r"(?:由\s*|by\s+)(\d[\d,]*)\s*(?:人|users?)", re.IGNORECASE)  # (fork)

#: 登录面板整页渲染时的表单. 其余页面把同一份表单放进导航的模态框, 两处都带密码框, 只有模态框祖先能区分.
_LOGIN_FORM = (
    '//form[contains(@class, "auth-view")][.//input[@type="password"]][not(ancestor::div[contains(@class, "modal")])]'
)


def reject_login_page(html: Selector, *, url: str, page: str = "detail") -> None:  # (fork)
    """站点要求登录的页面: 无码条目、无码演员档案, 以及按 IP 限次期间的搜索.

    受限时整页渲染登录面板, 状态码与正常页同为 200. 判据取面板自身 (整页渲染的表单), 不取「登入」文案:
    每个页面的导航都带这个词.
    整页登录表单一律判为登录墙, 不再因页面里有搜索结果容器而放行 (表单优先, 避免放宽判断); 无命中页的登录表单在导航模态框里,
    不命中 ``_LOGIN_FORM``, 自然交给调用方得到「未命中」. 2026-12-09 对 1007 份真实搜索页核对: 整页登录面板与「无结果容器」一一对应.
    """
    if html.xpath(_LOGIN_FORM):
        # ``page`` 标明哪种页面撞的墙: 只有搜索页的登录墙计入「匿名登录墙暂停」, 无码详情页游客本来就是登录页
        raise login_wall_error(url=url, detail="scraping.site_config.javdb.cookie", page=page)


#: 登录探测标记. 依据是公开页面的常见结构 (已登录导航有退出 / 个人页链接, 未登录有登录链接), 2026-12-12 开发版日志间接验证: 03:55 到 04:02 约 75 页正常页面没有触发一次未登录警告 (判定先看已登录标记), 真实已登录页面确实带这两个标记.
JAVDB_LOGIN_PROBE = LoginProbe(
    path="/",
    logged_in_markers=("/users/sign_out", "/users/profile"),
    logged_out_markers=("/login",),
    login_cookie_names=("remember_me_token",),
    suspended_markers=SUSPENDED_MARKERS,
    suspended_until_pattern=SUSPENDED_UNTIL_PATTERN,
    # 用户写的内容: 详情页下方的评论 / 短评列表. 精确选择器, 依据公开页面的常见结构推断, 没有对着 12-12 的真实页面核对 (当时没有原始页面库);
    # 探测第一次撞到停用页时原始页要留存下来, 以后补成夹具再核对. 没有声明的容器不剥, 宁可多判停用也不漏判.
    user_content_selectors=(".review-items", "#reviews", ".comment-list"),
)


_SIGNIN = 'form[action="/auth/signin"]'
#: 登录页的「登入」表单 (同页还有隐藏的注册表单, 选择器都限定在 signin 表单里). 2026-12-15 用真实登录页核对
#: (夹具 tests/crawlers/fixtures/javdb/login_form.html). 表单有图形验证码 ``_rucaptcha``, 程序只填账号密码、
#: 勾「保持登入」并把焦点移到验证码框. 成功以 ``remember_me_token`` 出现为准
#: (勾了「保持登入」站点才会设; 它也是 ``JAVDB_LOGIN_PROBE`` 的登录 cookie). 账号密码填在站点设置里.
JAVDB_LOGIN_FORM = LoginForm(
    path="/login",
    username_selector=f'{_SIGNIN} input[name="email"]',
    password_selector=f'{_SIGNIN} input[name="password"]',
    remember_selector=f'{_SIGNIN} input[name="remember"]',
    submit_selector=f'{_SIGNIN} button[type="submit"]',
    human_check_selector=f'{_SIGNIN} input[name="_rucaptcha"]',
    success_cookie_names=("remember_me_token",),
)


#: (fork) 预告取地址接口的网址在详情页的播放器上; 页面里没有视频地址, 要另外请求. 不登录时页面没有这一块.
_PREVIEW_DATA_URL = "//div[@id='preview-video-box']//video/@data-url"
_PREVIEW_LINK_SECONDS = 600.0
"""刚解析过的详情页里的接口网址 (带令牌) 多久内直接用, 不再重取详情页."""
_PREVIEW_LINKS_KEPT = 200


def preview_video_url(data: Any, base_url: str = "") -> str | None:
    """(fork) 从接口的 JSON 里找视频地址: 任意层级的第一个 ``.mp4`` / ``.m3u8`` 字符串. 登录后的返回格式没见过, 所以不认固定字段.
    完整地址与协议相对地址直接认; ``/`` 开头的站内路径按 ``base_url`` 拼."""
    if isinstance(data, str):
        url = f"https:{data}" if data.startswith("//") else data
        if not urlsplit(url).path.lower().endswith((".mp4", ".m3u8")):
            return None
        if url.startswith("/") and base_url:
            return urljoin(base_url, url)
        return url if url.startswith(("https://", "http://")) else None
    values = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
    return next((found for value in values if (found := preview_video_url(value, base_url))), None)


def _url_value(data: Any) -> tuple[bool, Any]:
    """(fork) 任意层级第一个 ``url`` 键的值: ``(有没有, 值)``."""
    if isinstance(data, dict) and "url" in data:
        return True, data["url"]
    values = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
    return next((found for value in values if (found := _url_value(value))[0]), (False, None))


def _url_shape(value: Any) -> str:
    """(fork) 认不出的地址值长什么样, 供日志排查. 不带原值: 路径与查询串可能含签名."""
    if not isinstance(value, str):
        return type(value).__name__
    try:
        parts = urlsplit(value)
        host = parts.hostname or "none"
    except ValueError:
        return f"str unparsable len={len(value)}"
    suffix = PurePosixPath(parts.path).suffix.lower()
    if len(suffix) > 8:
        suffix = ".other"
    return (
        f"str scheme={parts.scheme or 'none'} host={host} ext={suffix or 'none'} "
        f"query={'yes' if parts.query else 'no'} len={len(value)}"
    )


class JavDBCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        # 图片在 c0.jdbstatic.com 等独立图床上, 它和站点一样拒日本出口: 跟站点代理走 (Q46).
        return CrawlerProfile(  # (fork)
            name=SiteName.JAVDB,
            base_url="https://javdb.com",
            login_probe=JAVDB_LOGIN_PROBE,
            login_form=JAVDB_LOGIN_FORM,
            asset_domains=frozenset({"jdbstatic.com"}),
            reuse_known_url=True,
            # 按需抓取 (``SiteConfig.on_demand``, javdb 默认开) 时第三段能补的字段: 本站解析得出的; 简介与竖版封面本站没有.
            # 评分 / 评分人数不在这里: 它们不是「补空字段」, 由引擎在采纳时单独并入评分表.
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.ACTORS,
                    MetadataField.DIRECTORS,
                    MetadataField.TAGS,
                    MetadataField.SERIES,
                    MetadataField.RELEASE,
                    MetadataField.RUNTIME,
                    MetadataField.PUBLISHER,
                    MetadataField.STUDIO,
                    MetadataField.THUMB_URLS,
                    MetadataField.EXTRAFANART,
                    MetadataField.TRAILER_URLS,
                }
            ),
        )

    def _known_detail_url(self, url: str) -> str:
        """旧地址统一补上 ``locale=zh`` (搜索页的地址带它, 详情页的栏位名按中文解析); 已带语言参数的不动."""
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if any(key == "locale" for key, _ in query):
            return url
        return urlunsplit(parts._replace(query=urlencode([*query, ("locale", "zh")])))

    picks_by_file_evidence = True

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        urls = await self._search_all(query, options)  # (fork)
        return urls[0] if urls else None

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str]:
        """结果番号取自条目声明的 ``div.video-title/strong``, 与入参同一部才命中; 同号的几个条目 (同一番号被不同片商复用) 全部返回, 站内排序.

        站点的番号恒省略开头的数字段, 由 ``select_number_index`` 的宽松一档承接. 欧美日期号在站内两套
        年份写法并存, 检索词只命中其中一套, 因此未命中时用另一种写法再检索一次.
        """
        number = query.number
        terms = [number]
        western = parse_western_number(number)
        if western is not None and western.alternate != number:
            terms.append(western.alternate)

        for term in terms:
            urls = await self._search_term(term, number)  # (fork)
            if urls:
                return urls
        return []

    async def _search_term(self, term: str, number: str) -> list[str]:  # (fork)
        search_url = f"{self.base_url}/search?q={quote(term)}&locale=zh"
        text = await self.client.get_html(search_url, cookies=self.cookies)
        html = Selector(text=text)
        reject_login_page(html, url=search_url, page="search")  # (fork)
        note_search_page_ok(self.client)

        candidates = [
            (href, found)
            for item in html.xpath("//a[@class='box']")
            if (href := extract_text(item, "@href"))
            and (found := extract_text(item, "div[@class='video-title']/strong/text()"))
        ]
        index = select_number_index([found for _, found in candidates], number)
        if index is None:  # (fork)
            return []
        same = [href for href, found in candidates if select_number_index([found], candidates[index][1]) is not None]
        return list(dict.fromkeys(urljoin(self.base_url, href) for href in [candidates[index][0], *same]))

    async def _scrape_hit(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._scrape(url, options, from_search=True)

    async def _scrape(  # (fork)
        self, url: str, options: FetchOptions | None = None, *, from_search: bool = False
    ) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=self.cookies)
        html = Selector(text=text)
        reject_login_page(html, url=url)

        number = extract_text(html, '//a[@class="button is-white copy-to-clipboard"]/@data-clipboard-text')
        if not number:
            # (fork) 搜索命中了但详情页没有番号 (半截页 / 出错页) 是暂时失败, 会再试; 已知地址与指定网址照旧返回 None.
            if from_search:
                raise broken_detail_error(text, url)
            return None

        title = extract_text(html, 'string(//h2[@class="title is-4"]/strong[@class="current-title"])')

        studio = extract_text(
            html,
            '//strong[contains(text(),"片商:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"片商:")]/../span/a/text()',
        )
        publisher = extract_text(
            html,
            '//strong[contains(text(),"發行:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"發行:")]/../span/a/text()',
        )
        runtime_str = extract_text(
            html,
            '//strong[contains(text(),"時長")]/following-sibling::span/text()',
            '//strong[contains(text(),"時長")]/../span/text()',
        )
        runtime = self._parse_runtime(runtime_str)

        release = extract_text(
            html,
            '//strong[contains(text(),"日期:")]/following-sibling::span/text()',
            '//strong[contains(text(),"日期:")]/../span/text()',
        )
        series = extract_text(
            html,
            '//strong[contains(text(),"系列:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"系列:")]/../span/a/text()',
        )
        # (fork, 清单 A-21) 系列页链接; 库里没有第二部用这个系列名时按需抓系列页, 看站点还列了哪些作品.
        series_page = extract_text(
            html,
            '//strong[contains(text(),"系列:")]/following-sibling::span/a/@href',
            '//strong[contains(text(),"系列:")]/../span/a/@href',
        )
        series_works = kept_series_works(series) if series else []
        if not series_works and series and series_page and wants_series_page(number, series, title or ""):
            series_works = await self._series_works(series_page)
        directors = extract_all_texts(
            html,
            '//strong[contains(text(),"導演:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"導演:")]/../span/a/text()',
        )
        tags = extract_all_texts(
            html,
            '//strong[contains(text(),"類別:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"類別:")]/../span/a/text()',
        )
        tags = [t.strip() for t in tags if t.strip()]

        actors = _parse_actors(html)

        thumb_url = extract_text(html, "//img[@class='video-cover']/@src")

        score_text = extract_text(html, "//span[@class='score-stars']/following-sibling::text()[1]")
        # 站内评分是五分制.
        score = self._parse_score(score_text)
        score_count = self._parse_score_count(score_text)

        # (fork) 部分片的 tile-item 链接只有图床根地址 (``https://c0.jdbstatic.com/``), 没有路径的不是图 (Q206).
        extrafanart = [
            href
            for href in extract_all_texts(
                html, "//div[@class='tile-images preview-images']/a[@class='tile-item']/@href"
            )
            if urlsplit(href).path not in ("", "/")
        ]
        trailer_url = extract_text(html, "//video[@id='preview-video']/source/@src")
        self._note_preview_link(url, html)  # (fork)

        return MediaMetadata(
            number=number,
            title=title,
            actors=actors,
            studio=studio or None,
            publisher=publisher or None,
            release=release or None,
            release_physical=release or None,  # (fork)
            runtime=runtime,
            tags=tags,
            series=series or None,
            series_page=series_page or None,  # (fork)
            series_works=series_works,
            directors=directors,
            thumb_urls=[thumb_url] if thumb_url else [],
            score=score,
            score_max=5.0,
            score_count=score_count,  # (fork)
            extrafanart=extrafanart,
            trailer_urls=[trailer_url] if trailer_url else [],
            source_url=url,
            external_id=url,
        )

    def _note_preview_link(self, detail_url: str, html: Selector) -> None:
        link = extract_text(html, _PREVIEW_DATA_URL)
        if not link:
            return
        links = self.__dict__.setdefault("_preview_links", {})
        links.pop(detail_url, None)
        links[detail_url] = (urljoin(self.base_url, link), time.monotonic())
        while len(links) > _PREVIEW_LINKS_KEPT:
            del links[next(iter(links))]

    async def preview_trailer(self, detail_url: str) -> tuple[str | None, str]:
        """(fork) 这部片的预告地址: ``(地址, "")`` 或 ``(None, 原因)``. 只在需要时调 (见 ``handlers/javdb_preview.py``):
        刚取过详情页时一次请求, 否则两次 (详情页 + 接口). 限速、预算、停用与登录闸同刮削."""
        return await with_account(self, lambda: self._preview_guarded(detail_url))

    async def _preview_guarded(self, detail_url: str) -> tuple[str | None, str]:
        probe = guard_site_access(self.client, self.base_url)
        try:
            return await self._preview(detail_url)
        finally:
            if probe:
                self.client.end_probe()

    async def _preview(self, detail_url: str) -> tuple[str | None, str]:
        noted = self.__dict__.get("_preview_links", {}).pop(detail_url, None)
        if noted is None or time.monotonic() - noted[1] > _PREVIEW_LINK_SECONDS:
            html = Selector(text=await self.client.get_html(detail_url, cookies=self.cookies))
            reject_login_page(html, url=detail_url)
            link = extract_text(html, _PREVIEW_DATA_URL)
            if not link:
                return None, "no_preview_box"
            api = urljoin(self.base_url, link)
        else:
            api = noted[0]
        if urlsplit(api).netloc != urlsplit(self.base_url).netloc:
            return None, "unexpected_host"  # 带登录 cookie 的请求只发给本站
        headers = {"Referer": detail_url, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        try:
            data = await self.client.get_json(api, headers=headers, cookies=self.cookies)
        except RequestError as exc:
            if exc.http_status == 401:
                return None, "login_required"
            raise
        except ValueError:
            return None, "not_json"
        if found := preview_video_url(data, self.base_url):
            return found, ""
        if isinstance(data, dict) and data.get("login_required"):
            return None, "login_required"
        keys = ",".join(sorted(map(str, data))) if isinstance(data, dict) else type(data).__name__
        present, value = _url_value(data)
        shape = f" (url: {_url_shape(value)})" if present else ""
        return None, f"unrecognized: {keys[:40]}{shape}"[:160]

    async def _series_works(self, path: str) -> list[list[str]]:
        """(fork, 清单 A-21) 系列页第一页列出的作品 ``[番号, 片名]``; 条目结构同搜索页. 取不到只记日志 (详情页照常用, 下次刮削再试)."""
        url = self._known_detail_url(urljoin(self.base_url, path))  # 系列页地址自带查询串时合并
        try:
            text = await self.client.get_html(url, cookies=self.cookies)
            html = Selector(text=text)
            reject_login_page(html, url=url)
        except SourceError as exc:
            logger.warning("series page unavailable", url=url, error=str(exc))
            note_series_page_failure(SiteName.JAVDB.value, exc)
            return []
        works: dict[str, str] = {}
        for item in html.xpath("//a[@class='box']"):
            if number := extract_text(item, "div[@class='video-title']/strong/text()"):
                title = "".join(item.xpath("div[@class='video-title']/text()").getall()).strip()
                works.setdefault(number, title)
        return [[number, title] for number, title in works.items()]

    @staticmethod
    def _parse_runtime(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None

    @staticmethod  # (fork)
    def _parse_score_count(text: str) -> int | None:
        """评分人数: 中文界面形如 ``由1074人評價``, 英文界面形如 ``by 1074 users``; 认不出返回 None."""
        match = _SCORE_COUNT_PATTERN.search(text)
        if match is None:
            return None
        count = int(match.group(1).replace(",", ""))
        return count if count > 0 else None

    @staticmethod
    def _parse_score(text: str) -> float | None:
        if not text:
            return None
        match = re.search(r"(\d+\.?\d*)", text)
        return float(match.group(1)) if match else None
