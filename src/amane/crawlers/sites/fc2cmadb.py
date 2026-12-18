"""FC2CMADB (fc2cmadb.com, 原 fc2ppvdb.com) 作品页: fc2 路由的 FC2 专用索引, 沿用来源 ID ``fc2ppvdb``.

站点 2026 年中从 fc2ppvdb.com 迁到 fc2cmadb.com (旧域名现在是 Cloudflare 526), 页面改成 Laravel + Inertia: 服务端只输出一个
带 ``data-page`` 属性的 ``<script>`` (旧版 Inertia 是 ``<div id="app" data-page="...">``), 里面的 JSON 才是页面数据, HTML 里没有可用的
元素. 作品页 ``/articles/<商品 ID>`` 游客可读, ``props.article`` 给出标题、卖家 (``writer``)、发售日、时长、标签、封面与「已下架」标记;
不存在的商品 ID 返回 404.

出演者是延迟加载的 prop (``deferredProps``): 首屏 JSON 里没有, 要对同一网址再发一次 Inertia 部分重载请求 (``X-Inertia-*`` 请求头,
返回 JSON). 站点只给登录用户显示这一栏 (演员页 ``/actresses/<id>`` 对游客 403), 所以 ``community_actresses`` 只在首屏显示已登录
(``props.auth.user`` 是对象) 时才请求; 这份对应关系是站方或网友维护的, 没有依据字段, 不进影片的出演者 (``fetch`` 不产出 ``actors``).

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
from ...net.errors import FailureReason, RequestError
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
    out: list[CommunityActress] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aliases = tuple(
            dict.fromkeys(a for a in _ALIAS_SPLIT.split(str(item.get("alias_name") or "")) if a and a != name)
        )
        out.append(
            CommunityActress(
                actress_id=item["id"], name=name, aliases=aliases, url=f"{base_url}{_ACTRESS_PATH}{item['id']}"
            )
        )
    return out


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
        """取作品页首屏; 404 (站内没有该商品) 与认不出的页面都是 ``None``."""
        try:
            text = await self.client.get_html(url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        page = parse_inertia_page(text)
        return page if page is not None and page.component == _SHOW_COMPONENT else None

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
        headers = {
            "X-Inertia": "true",
            "X-Inertia-Version": page.version,
            "X-Inertia-Partial-Component": page.component,
            "X-Inertia-Partial-Data": "actresses",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "text/html, application/xhtml+xml",
        }
        payload = await self.client.get_json(url, headers=headers, cookies=self.cookies)
        return CommunityCast(CastState.FOUND, url, tuple(parse_actresses(payload, self.base_url)))
