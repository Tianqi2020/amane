"""FC2CMADB (fc2cmadb.com, 原 fc2ppvdb.com) 作品页: fc2 路由的 FC2 专用索引, 沿用来源 ID ``fc2ppvdb``.

站点 2026 年中从 fc2ppvdb.com 迁到 fc2cmadb.com (旧域名现在是 Cloudflare 526), 页面改成 Laravel + Inertia: 服务端只输出一个
带 ``data-page`` 属性的 ``<script>`` (旧版 Inertia 是 ``<div id="app" data-page="...">``), 里面的 JSON 才是页面数据, HTML 里没有可用的
元素. 作品页 ``/articles/<商品 ID>`` 游客可读, ``props.article`` 给出标题、卖家 (``writer``)、发售日、时长、标签、封面与「已下架」标记;
不存在的商品 ID 返回 404.

出演者是延迟加载的 prop (``deferredProps``): 首屏 JSON 里没有, 要对同一网址再发一次 Inertia 部分重载请求 (``X-Inertia-*`` 请求头,
返回 JSON). 站点只给登录用户显示这一栏 (演员页 ``/actresses/<id>`` 对游客 403), 所以 ``community_actresses`` 只在首屏显示已登录
(``props.auth.user`` 是对象) 时才请求; 这份对应关系是站方或网友维护的, 没有依据字段, 不进影片的出演者 (``fetch`` 不产出 ``actors``).
反方向 ``actress_works`` 取演员页的延迟 prop ``articles`` (Laravel 分页对象, ``?page=N``), 同样只在登录时请求.

登录走站点设置里的登录窗口 (``LOGIN_FORM``): 表单里有 Cloudflare Turnstile, 程序只填邮箱密码、勾「记住我」, 不点登录按钮.
Inertia 登录后不整页刷新, 首屏 JSON 不会变成已登录, 所以窗口以 Laravel 的「记住我」cookie 判成功. 探测 (``LOGIN_PROBE``) 不声明
未登录标记: 作品页游客也能读, 登录过期不该让刮削熔断停掉这个站; 过期只体现在 ``CastState.LOGIN_EXPIRED``.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, override

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, RequestError, SourceError, classify_block
from ..base import Crawler, CrawlerProfile, guard_site_access
from ..login_form import LoginForm
from ..login_probe import LoginProbe
from ..models import FetchOptions, MediaMetadata, SearchQuery
from ..parsing import fc2_article_id, fc2_number

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient

HOST = "fc2cmadb.com"
_ARTICLE_PATH = "/articles/"
_ACTRESS_PATH = "/actresses/"
_SHOW_COMPONENT = "Articles/Show"
_ACTRESS_COMPONENT = "Actresses/Show"
_CENSORED_MARK = "有"
_ALIAS_SPLIT = re.compile(r"\s+")
_DURATION = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")
_PAGE_CACHE_SIZE = 32

REMEMBER_COOKIE = "remember_web_59ba36addc2b2f9401580f014c7f58ea4e30989d"
"""Laravel 默认 web 守卫「记住我」cookie 的名字 (``remember_web_`` + sha1 ``Illuminate\\Auth\\SessionGuard``); 游客也有会话 cookie, 只有它表示登录过."""

LOGIN_FORM = LoginForm(
    path="/login",
    username_selector="#email",
    password_selector="#password",
    remember_selector='input[name="remember"]',
    success_cookie_names=(REMEMBER_COOKIE,),
)
LOGIN_PROBE = LoginProbe(
    path="/", logged_in_markers=('"auth":{"user":{',), logged_out_markers=(), login_cookie_names=(REMEMBER_COOKIE,)
)


@dataclass(frozen=True)
class InertiaPage:
    """首屏 JSON 里本模块用到的部分."""

    component: str
    version: str | None
    props: dict[str, Any]
    deferred: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class CommunityActress:
    """站内一条出演者记录: 主名常是卖家给的噱头名, ``aliases`` 混着 AV 艺名、读音与噱头名, 站点不区分."""

    actress_id: int
    name: str
    aliases: tuple[str, ...]
    url: str


class CastState(StrEnum):
    FOUND = "found"
    """取到了出演者栏 (可以是 0 人)."""
    NOT_LOGGED_IN = "not_logged_in"
    """没配站点 cookie, 没有请求."""
    LOGIN_EXPIRED = "login_expired"
    """配了 cookie 但首屏显示未登录: 要在站点设置里重新登录."""
    NOT_FOUND = "not_found"
    """站内没有这部作品."""
    NO_CAST_FIELD = "no_cast_field"
    """已登录但首屏没声明出演者栏 (站点改版时会出现)."""


@dataclass(frozen=True)
class CommunityCast:
    state: CastState
    url: str
    actresses: tuple[CommunityActress, ...] = ()


class WorksState(StrEnum):
    FOUND = "found"
    """取到了这一页作品列表 (可以是 0 部)."""
    NOT_LOGGED_IN = "not_logged_in"
    LOGIN_EXPIRED = "login_expired"
    """配了 cookie 但站点当游客对待 (首屏未登录或演员页 403)."""
    NOT_FOUND = "not_found"
    """站内没有这位演员."""
    NO_WORKS_FIELD = "no_works_field"
    """已登录但首屏没声明作品列表 (站点改版时会出现)."""


@dataclass(frozen=True)
class ActressWork:
    """演员页作品列表里的一条: 编号是 FC2 商品号 (``video_id``), 不是站内库 id."""

    video_id: int
    title: str
    release_date: str | None
    runtime: int | None
    seller: str | None
    censored: bool
    """站内标了「有」(有码)."""
    removed: bool
    """站内标了已下架 (``not_found``)."""


@dataclass(frozen=True)
class ActressWorksPage:
    state: WorksState
    url: str
    page: int
    actress: CommunityActress | None = None
    """首屏里的演员 (主名、别名), 只在取到首屏时有."""
    last_page: int = 0
    total: int = 0
    works: tuple[ActressWork, ...] = ()


def is_logged_in(page: InertiaPage) -> bool:
    auth = page.props.get("auth")
    return isinstance(auth, dict) and isinstance(auth.get("user"), dict)


def article_url(base_url: str, number: str) -> str | None:
    """番号 → 作品页网址; 不是 FC2 番号返回 ``None``."""
    article_id = fc2_article_id(number)
    return f"{base_url}{_ARTICLE_PATH}{article_id}" if article_id else None


def parse_inertia_page(text: str) -> InertiaPage | None:
    """取首屏 JSON; 页面里没有或不是合法 JSON 时 ``None``."""
    html = Selector(text=text)
    raw = html.xpath("//script[@data-page]/text()").get() or html.xpath("//*[@id='app']/@data-page").get()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("props"), dict):
        return None
    deferred = data.get("deferredProps")
    names = (
        {str(name) for group in deferred.values() if isinstance(group, list) for name in group}
        if isinstance(deferred, dict)
        else set()
    )
    version = data.get("version")
    return InertiaPage(
        component=str(data.get("component") or ""),
        version=str(version) if version is not None else None,
        props=data["props"],
        deferred=frozenset(names),
    )


def parse_duration(text: str | None) -> int | None:
    """``HH:MM:SS`` / ``MM:SS`` → 分钟 (四舍五入, 不足 1 分钟记 1); 认不出返回 ``None``."""
    match = _DURATION.match((text or "").strip())
    if match is None:
        return None
    seconds = int(match.group(1) or 0) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
    return max(1, round(seconds / 60)) if seconds else None


def parse_article(page: InertiaPage, url: str) -> MediaMetadata | None:
    """作品页首屏 → 元数据; 没有 ``article`` 或缺商品 ID / 标题时 ``None``."""
    article = page.props.get("article")
    if not isinstance(article, dict):
        return None
    video_id = article.get("video_id")
    title = str(article.get("title") or "").strip()
    if video_id is None or not title:
        return None
    writer = article.get("writer")
    studio = str(writer.get("name") or "").strip() if isinstance(writer, dict) else ""
    tags = [str(tag["name"]).strip() for tag in article.get("tags") or [] if isinstance(tag, dict) and tag.get("name")]
    cover = str(article.get("image_url") or "").strip()
    return MediaMetadata(
        number=fc2_number(str(video_id), ppv=False),
        title=title,
        studio=studio or None,
        release=article.get("release_date") or None,
        runtime=parse_duration(article.get("duration")),
        tags=[tag for tag in tags if tag],
        thumb_urls=[cover] if cover else [],
        source_url=url,
    )


def parse_actresses(payload: object, base_url: str) -> list[CommunityActress]:
    """部分重载应答 (``{"component", "props": {"actresses": [...]}}``) → 出演者; 结构不符时为空."""
    props = payload.get("props") if isinstance(payload, dict) else None
    items = props.get("actresses") if isinstance(props, dict) else None
    return [a for a in (_actress(item, base_url) for item in (items if isinstance(items, list) else [])) if a]


def actress_url(base_url: str, actress_id: int) -> str:
    return f"{base_url}{_ACTRESS_PATH}{actress_id}"


def _actress(item: object, base_url: str) -> CommunityActress | None:
    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    aliases = tuple(dict.fromkeys(a for a in _ALIAS_SPLIT.split(str(item.get("alias_name") or "")) if a and a != name))
    return CommunityActress(actress_id=item["id"], name=name, aliases=aliases, url=actress_url(base_url, item["id"]))


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_actress_works(payload: object) -> tuple[int, int, list[ActressWork]] | None:
    """演员页部分重载应答 (``props.articles`` 是 Laravel 分页对象) → (总数, 末页, 本页作品); 结构不符时 ``None``.

    缺商品号或标题的条目跳过; ``not_found`` / ``censored`` 站点写成 ``1`` / ``"有"`` 或 ``null``.
    """
    props = payload.get("props") if isinstance(payload, dict) else None
    articles = props.get("articles") if isinstance(props, dict) else None
    if not isinstance(articles, dict) or not isinstance(articles.get("data"), list):
        return None
    works: list[ActressWork] = []
    for item in articles["data"]:
        if not isinstance(item, dict):
            continue
        video_id = _int(item.get("video_id"))
        title = str(item.get("title") or "").strip()
        if video_id is None or not title:
            continue
        writer = item.get("writer")
        seller = str(writer.get("name") or "").strip() if isinstance(writer, dict) else ""
        release = item.get("release_date")
        works.append(
            ActressWork(
                video_id=video_id,
                title=title,
                release_date=release if isinstance(release, str) and release else None,
                runtime=parse_duration(item.get("duration")),
                seller=seller or None,
                censored=item.get("censored") == _CENSORED_MARK,
                removed=bool(item.get("not_found")),
            )
        )
    total = _int(articles.get("total"))
    last_page = _int(articles.get("last_page"))
    return (total if total is not None else len(works), last_page if last_page is not None else 1, works)


class FC2CMADBCrawler(Crawler):
    def __init__(self, client: HttpClient, config: SiteConfig | None = None) -> None:
        super().__init__(client, config)
        # 检索确认时取到的首屏留给紧接着的详情阶段用, 一部片只请求一次; 实例被并发共用, 按网址存, 用过即删, 有上限.
        self._pages: OrderedDict[str, InertiaPage] = OrderedDict()

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.FC2PPVDB, base_url=f"https://{HOST}", login_probe=LOGIN_PROBE, login_form=LOGIN_FORM
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        return fc2_article_id(query.number) is not None

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        url = article_url(self.base_url, query.number)
        page = await self._load(url) if url is not None else None
        if url is None or page is None:
            return None
        self._pages[url] = page
        while len(self._pages) > _PAGE_CACHE_SIZE:
            self._pages.popitem(last=False)
        return url

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        page = self._pages.pop(url, None) or await self._load(url)
        return parse_article(page, url) if page is not None else None

    async def _load(self, url: str) -> InertiaPage | None:
        """取作品页首屏; 404 (站内没有该商品, 含以 200 返回的站内出错页) 是 ``None``.
        认不出的页面抛暂时失败, 不当「站内没有」."""
        try:
            text = await self.client.get_html(url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        page = parse_inertia_page(text)
        if page is not None and page.component == _SHOW_COMPONENT:
            return page
        if page is not None and page.component == "Error":
            return None
        reason = classify_block(text) or FailureReason.PARSE_ERROR
        raise SourceError(reason, detail="作品页认不出", url=url)

    async def community_actresses(self, number: str) -> CommunityCast | None:
        """按番号反查站内出演者 (社区记载); 不是 FC2 番号时 ``None``.

        没配站点 cookie 不请求. 否则先取首屏 (拿 Inertia 版本号, 并确认仍是登录状态), 再对同一网址发部分重载请求只要 ``actresses``:
        已登录时每次 2 个请求, 登录过期或站内没有该作品时 1 个.
        """
        url = article_url(self.base_url, number)
        if url is None:
            return None
        if not self.cookies:
            return CommunityCast(CastState.NOT_LOGGED_IN, url)
        probe = guard_site_access(self.client, url)  # 账号停用 / 熔断 / 请求预算与刮削共用一道闸
        try:
            return await self._community_cast(url)
        finally:
            if probe:
                self.client.end_probe()

    async def _community_cast(self, url: str) -> CommunityCast:
        page = await self._load(url)
        if page is None:
            return CommunityCast(CastState.NOT_FOUND, url)
        if not is_logged_in(page):
            return CommunityCast(CastState.LOGIN_EXPIRED, url)
        if page.version is None or "actresses" not in page.deferred:
            return CommunityCast(CastState.NO_CAST_FIELD, url)
        payload = await self.client.get_json(url, headers=_partial_headers(page, "actresses"), cookies=self.cookies)
        return CommunityCast(CastState.FOUND, url, tuple(parse_actresses(payload, self.base_url)))

    async def actress_works(self, actress_id: int, page: int = 1) -> ActressWorksPage:
        """站内一位演员的作品列表第 ``page`` 页 (每页 30 部, 按发售日从新到旧; 社区记载).

        没配站点 cookie 不请求. 否则先取 ``/actresses/<id>?page=N`` 首屏 (版本号与登录状态), 再对同一网址部分重载只要
        ``articles``: 每页 2 个请求. 演员页只对登录用户开放, 游客是 403, 记为登录过期.
        """
        url = actress_url(self.base_url, actress_id) + (f"?page={page}" if page > 1 else "")
        if not self.cookies:
            return ActressWorksPage(WorksState.NOT_LOGGED_IN, url, page)
        probe = guard_site_access(self.client, url)
        try:
            return await self._actress_works(url, page)
        finally:
            if probe:
                self.client.end_probe()

    async def _actress_works(self, url: str, page_no: int) -> ActressWorksPage:
        try:
            text = await self.client.get_html(url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return ActressWorksPage(WorksState.NOT_FOUND, url, page_no)
            if exc.reason is FailureReason.LOGIN_REQUIRED or exc.http_status == 403:
                return ActressWorksPage(WorksState.LOGIN_EXPIRED, url, page_no)
            raise
        page = parse_inertia_page(text)
        if page is None or page.component != _ACTRESS_COMPONENT:
            return ActressWorksPage(WorksState.NOT_FOUND, url, page_no)
        if not is_logged_in(page):
            return ActressWorksPage(WorksState.LOGIN_EXPIRED, url, page_no)
        actress = _actress(page.props.get("actress"), self.base_url)
        if page.version is None or "articles" not in page.deferred:
            return ActressWorksPage(WorksState.NO_WORKS_FIELD, url, page_no, actress)
        payload = await self.client.get_json(url, headers=_partial_headers(page, "articles"), cookies=self.cookies)
        parsed = parse_actress_works(payload)
        if parsed is None:
            return ActressWorksPage(WorksState.NO_WORKS_FIELD, url, page_no, actress)
        total, last_page, works = parsed
        return ActressWorksPage(WorksState.FOUND, url, page_no, actress, last_page, total, tuple(works))


def _partial_headers(page: InertiaPage, prop: str) -> dict[str, str]:
    """Inertia 部分重载: 同一网址只要 ``prop`` 这一个延迟 prop, 应答是 JSON."""
    return {
        "X-Inertia": "true",
        "X-Inertia-Version": page.version or "",
        "X-Inertia-Partial-Component": page.component,
        "X-Inertia-Partial-Data": prop,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "text/html, application/xhtml+xml",
    }
