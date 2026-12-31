"""JavLibrary 站点读写: ``SyncGateway`` 协议与基于爬虫请求栈的实现.

读取走 ``HttpClient.get_html`` (需要时经 solver 渲染); 写入走 ``HttpClient.post_form_via_solver`` (带登录 cookie 时复用 solver 的 Cloudflare clearance 直连, solver 自己不转发 cookie; 站点前有 Cloudflare,
直连 POST 是 403). 每个请求前过一遍站点总闸 (账号停用 / 登录熔断 / 请求预算), 与刮削共用同一份预算.
异常只有两种: ``SyncStopped`` (整体停) 与 ``ItemFailed`` (这部失败); 日志与异常里不含 cookie 与页面原文.
"""

from __future__ import annotations

import html
import json
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote, urlparse

import structlog

from ..crawlers.base import guard_site_access
from ..net.errors import FailureReason, SendWithdrawn, SourceError
from ..net.host_exclusive import HostExclusive
from ..net.site_session import BUDGET_EXHAUSTED_DETAIL
from ..transient import NETWORK_SITE_REASONS
from .errors import ItemFailed, StopReason, SyncStopped
from .parse import (
    DetailState,
    ListKind,
    ListPage,
    NotAListPage,
    NotASearchPage,
    SearchHit,
    parse_detail_state,
    parse_list_page,
    parse_search_result,
)
from .plan import StateKind

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from ..crawlers.http import HttpClient

logger = structlog.get_logger()

#: 站点写接口的 ``type`` 参数与状态的对应. 出处: 影片页脚本 ``js/videocensored.min.js`` (12-15 静态解包核对, 没有对账号写入):
#: ``.favoritetype`` 按钮按所在 ``span`` 的 id 选 type —— ``watched`` 1、``owned`` 2、``subscribed`` 3, 请求体是
#: ``type=<type>&targetid=$ajaxid`` (POST, 应答 JSON). 与页面上三个按钮的排列顺序 (想要 / 看过 / 拥有) 不同, 不能按顺序推断.
#: 「拥有」(type 2) 已于 12-16 在真实账号核对 (SSIS-961 加 / 撤成功, 账号复原).
FAVORITE_TYPE: dict[str, int] = {"watched": 1, "owned": 2, "subscribed": 3}

#: 硬闸: ``FAVORITE_TYPE`` 已按站点脚本核对; 对真实账号写一次、确认应答与页面状态都对上之后才改为真. 为假时同步任务拒绝写入 (照常读清单、存想要清单、算待办),
#: 界面开关禁用并提示「写接口参数待实测核对」; ``HttpGateway.write`` 本身也拒绝, 不依赖调用方自觉.
FAVORITE_TYPE_VERIFIED = True
# 12-15 已对真实账号核对 (SSIS-961, 原本三项都没标): 加「我想要」应答 {"ERROR":1,...}、页面状态变为已想要; 撤掉应答 {"ERROR":1,...}、状态复原.

_ADD_PATH = "/ajax/ajax_cv_favoriteadd.php"
_REMOVE_PATH = "/ajax/ajax_cv_favoriteremove.php"
_REJECTED_STATUSES = frozenset({401, 403})

_STOP_BY_REASON: dict[FailureReason, StopReason] = {
    FailureReason.ACCOUNT_SUSPENDED: StopReason.ACCOUNT_SUSPENDED,
    FailureReason.LOGIN_REQUIRED: StopReason.LOGIN_LOST,
    FailureReason.RATE_LIMITED: StopReason.SITE_BLOCKED,
    FailureReason.CLOUDFLARE_CHALLENGE: StopReason.SITE_BLOCKED,
    FailureReason.CLOUDFLARE_BLOCKED: StopReason.SITE_BLOCKED,
    FailureReason.IP_BANNED: StopReason.SITE_BLOCKED,
    FailureReason.GEO_RESTRICTED: StopReason.SITE_BLOCKED,
    FailureReason.AGE_VERIFICATION: StopReason.SITE_BLOCKED,
    FailureReason.CRAWLER_UNAVAILABLE: StopReason.SOLVER_UNAVAILABLE,
}


_TAG = re.compile(r"<[^>]*>")

#: 写接口 ``ERROR`` 值的可读说明 (只写进日志, 不进账本). 影片页脚本 (12-15 解包) 对收藏写接口只分 ``ERROR > 0`` 成功与其余出错
#: (统一弹「出错」提示, 提示文字在站点语言文件里, 本机取不到); 脚本里 -2 只在别的写接口 (评分 / 收藏人物等) 有单独提示.
#: -1 与登录态的关系未被脚本证实: 12-15 实测它出现在写请求没带上登录 cookie 时 (现已改为经 clearance 直连带登录态发送, 见 ``SolverBackend.post_form``), 因此作为「疑似未登录」说明.
_WRITE_ERROR_TEXT: dict[int, str] = {
    -1: "站点拒绝 (ERROR -1): 疑似请求没带登录态",
    -2: "站点拒绝 (ERROR -2): 脚本里是单独的一类错误提示, 含义未核实",
}


def describe_write_error(code: float) -> str:
    return _WRITE_ERROR_TEXT.get(int(code), f"站点拒绝 (ERROR {int(code)}): 脚本只分成功与出错, 含义未核实")


def _json_text(body: str) -> str | None:
    """应答正文里的 JSON 对象文本: 正文本身就是 ``{...}``, 或浏览器把 JSON 渲染成 ``<html>…<pre>{...}</pre>…</html>`` /
    ``<html><head></head><body>{...}</body></html>`` 这类外壳 (剥掉标签、还原 HTML 实体后, 整体仍须是一个对象)."""
    text = body.strip()
    if text.startswith("{"):
        return text
    stripped = html.unescape(_TAG.sub("", text)).strip()
    return stripped if stripped.startswith("{") else None


def write_error_code(body: str) -> float | None:
    """写接口应答里的 ``ERROR`` 值 (按站点脚本 ``ERROR > 0`` 的口径转成数: 数字或数字字符串); 不是这种应答时 None.

    写请求经过盾服务 / 浏览器栈发出, JSON 接口的应答可能被渲染成带 HTML 外壳的页面, 见 ``_json_text``."""
    text = _json_text(body)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    code = data.get("ERROR") if isinstance(data, dict) else None
    if isinstance(code, bool):
        return None
    if isinstance(code, int | float):
        return float(code)
    if isinstance(code, str):
        try:
            return float(code.strip())
        except ValueError:
            return None
    return None


def write_succeeded(status: int, body: str) -> bool:
    """写接口应答算不算业务成功: 2xx、正文不是登录页, 且是站点脚本认的成功应答 —— ``ERROR`` 大于 0
    (影片页脚本 ``videocensored.min.js`` 据此把按钮切成「已…」; ``ERROR`` 为 -2 或别的值时它弹错误提示).
    拦截页在更下层的 ``post_form_via_solver`` 已判掉. 重复添加、参数错误各返回什么还没对真实账号核对过.
    """
    if not (200 <= status < 300) or 'type="password"' in body:
        return False
    code = write_error_code(body)
    return code is not None and code > 0


class SyncGateway(Protocol):
    async def fetch_list(self, kind: ListKind, page: int) -> ListPage: ...

    async def fetch_detail(self, video_code: str) -> DetailState: ...

    async def search(self, number: str) -> SearchHit: ...

    async def write(
        self,
        kind: StateKind,
        ajax_id: str,
        *,
        add: bool,
        video_code: str | None = None,
        confirm: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool: ...

    def film_segment(self) -> AbstractAsyncContextManager[None]:
        """一部片的独占段: 段内别的 JavLibrary 请求不会插进来; 段内取到的详情页可被这部片的各次写入复用."""
        ...


@dataclass(slots=True)
class _OpenPage:
    """独占段里最近打开的详情页 (站点把写入绑在最近打开的那一页上)."""

    video_code: str | None = None
    ajax_id: str | None = None

    def remember(self, detail: DetailState) -> None:
        self.video_code, self.ajax_id = detail.video_code, detail.ajax_id


_SEGMENT: ContextVar[_OpenPage | None] = ContextVar("javlibrary_film_segment", default=None)


def translate_source_error(exc: SourceError) -> SyncStopped | ItemFailed:
    """站点请求失败 → 整体停 / 单部失败. 预算用完 (没发请求) 单列一类, 其余 429 算站点限流."""
    if exc.reason is FailureReason.RATE_LIMITED and exc.detail == BUDGET_EXHAUSTED_DETAIL:
        return SyncStopped(StopReason.BUDGET_EXHAUSTED)
    stop = _STOP_BY_REASON.get(exc.reason)
    if stop is not None:
        return SyncStopped(stop)
    return ItemFailed(exc.reason.value)


class HttpGateway:
    def __init__(self, client: HttpClient, base_url: str) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._own_exclusive = HostExclusive()

    async def _guarded[T](self, url: str, call: Callable[[], Awaitable[T]]) -> T:
        probe = False
        try:
            probe = guard_site_access(self._client, url)
            return await call()
        except SourceError as exc:
            raise translate_source_error(exc) from exc
        finally:
            if probe:
                self._client.end_probe()

    def _login_lost(self) -> SyncStopped:
        """页面是登录页. 触发登录熔断的调用保留 (无害), 但 JavLibrary 没声明登录 cookie 名 (不去猜), 熔断对它不一定生效;
        可靠的提示只有任务结果里的「登录已失效, 请点登录」."""
        self._client.trip_login_circuit("login_required", strong=True)
        return SyncStopped(StopReason.LOGIN_LOST)

    async def fetch_list(self, kind: ListKind, page: int) -> ListPage:
        url = f"{self._base}/cn/mv_{kind.value}.php?page={page}"
        try:
            html = await self._guarded(url, lambda: self._client.get_html(url))
        except ItemFailed as exc:  # (fork) 清单页都取不到是整体连不上, 不是某一部片的事
            if exc.category in NETWORK_SITE_REASONS:
                raise SyncStopped(StopReason.UNREACHABLE) from exc
            logger.warning("javlibrary list page failed", list=kind.value, page=page, result=exc.category)
            raise SyncStopped(StopReason.PAGE_UNRECOGNIZED) from exc
        try:
            return parse_list_page(html)
        except NotAListPage as exc:
            if exc.logged_out:
                raise self._login_lost() from exc
            raise SyncStopped(StopReason.PAGE_UNRECOGNIZED) from exc

    async def fetch_detail(self, video_code: str) -> DetailState:
        url = f"{self._base}/cn/?v={quote(video_code)}"
        html = await self._guarded(url, lambda: self._client.get_html(url))
        state = parse_detail_state(html)
        if state is None:
            raise ItemFailed("parse_error")
        if (page := _SEGMENT.get()) is not None:
            page.remember(state)
        return state

    async def search(self, number: str) -> SearchHit:
        url = f"{self._base}/cn/vl_searchbyid.php?keyword={quote(number)}"
        html = await self._guarded(url, lambda: self._client.get_html(url))
        try:
            hit = parse_search_result(html, number)
        except NotASearchPage as exc:
            raise ItemFailed("page_unrecognized") from exc
        if hit.detail is not None and (page := _SEGMENT.get()) is not None:
            page.remember(hit.detail)  # 唯一命中时检索结果就是详情页, 也是最近打开的一页
        return hit

    def _exclusive(self) -> HostExclusive:
        """该账号 (站点主机) 的独占段登记处: 与刮削共用同一个出站通道的那份; 通道对象没有 (测试替身) 时用本网关自己的."""
        try:
            shared = self._client.web_client.host_exclusive
        except AttributeError:  # 通道对象没有 (测试替身)
            return self._own_exclusive
        return shared if isinstance(shared, HostExclusive) else self._own_exclusive

    @asynccontextmanager
    async def film_segment(self) -> AsyncGenerator[None]:
        """一部片的独占段 (取详情页 / 检索 / 全部写入): 同账号站点主机上别的请求不能插进来. 已在段里 (同一任务嵌套) 时直接用外层的."""
        if _SEGMENT.get() is not None:
            yield
            return
        host = urlparse(self._base).hostname or self._base
        async with self._exclusive().exclusive(host):
            token = _SEGMENT.set(_OpenPage())
            try:
                yield
            finally:
                _SEGMENT.reset(token)

    async def write(
        self,
        kind: StateKind,
        ajax_id: str,
        *,
        add: bool,
        video_code: str | None = None,
        confirm: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """写入一个状态. 在独占段 (``film_segment``) 里完成: 段内别的 JavLibrary 请求 (刮削、检索、列表) 不会插进来,
        写入用的是段内最近打开的那一页上的 ``ajax_id`` (不复用早先取到的).

        依据是用户在浏览器上的观察 (同账号先开页面 A 再开页面 B, A 上的按钮就点不了), 没法在本机实测站点行为.
        调用方已在同一个段里打开过这部片的详情页时 (解析 ``ajax_id`` 那一步) 直接复用那一页, 同一部片的几次写入也共用它, 不再每个写入重开;
        站点按业务拒绝 (``ERROR`` 不是成功值) 时重新打开详情页再写一次, 只重试一次; 仍失败按 ``ItemFailed`` 记, 不当成功.
        没给 ``video_code`` (账本里没有站内编号) 时只写、不重开页面.

        ``confirm`` 在每个写请求发出前调用 (含重试那次; 排进通道前一次, 名额、限速、过盾等完真正发出前再一次): 返回假就不发, 本方法返回假; 写成返回真."""
        if not FAVORITE_TYPE_VERIFIED:
            raise SyncStopped(StopReason.PARAMS_UNVERIFIED)
        async with self.film_segment():
            page = _SEGMENT.get()
            current = ajax_id
            for attempt in (1, 2):
                if video_code is not None:
                    if attempt == 1 and page is not None and page.video_code == video_code and page.ajax_id:
                        current = page.ajax_id  # 段内刚打开过这一页: 复用
                    else:
                        current = await self._fresh_ajax_id(video_code, fallback=current)
                if confirm is not None and not await confirm():
                    return False
                try:
                    await self._post_write(kind, current, add=add, confirm=confirm)
                    return True
                except SendWithdrawn:  # 排名额 / 限速 / 过盾期间取消了: 没发
                    return False
                except ItemFailed as failure:
                    if attempt == 2 or video_code is None or not failure.category.startswith("site_error_"):
                        raise
                    logger.info("javlibrary write retry after reopening page", category=failure.category)
        raise AssertionError("unreachable")

    async def _fresh_ajax_id(self, video_code: str, *, fallback: str) -> str:
        """刚打开这部片的详情页, 取页面上的 ``ajax_id``; 与传入的不同时以页面为准 (站点把写入绑在最近打开的页面上)."""
        detail = await self.fetch_detail(video_code)
        if detail.ajax_id is None:
            raise ItemFailed("no_ajax_id")
        if detail.ajax_id != fallback:
            logger.info("javlibrary write ajax id refreshed")
        return detail.ajax_id

    async def _post_write(
        self, kind: StateKind, ajax_id: str, *, add: bool, confirm: Callable[[], Awaitable[bool]] | None
    ) -> None:
        url = f"{self._base}{_ADD_PATH if add else _REMOVE_PATH}"
        data = {"type": str(FAVORITE_TYPE[kind.value]), "targetid": ajax_id}
        result = await self._guarded(url, lambda: self._client.post_form_via_solver(url, data=data, confirm=confirm))
        if result.status in _REJECTED_STATUSES:
            raise SyncStopped(StopReason.WRITE_REJECTED)
        if 'type="password"' in result.body:
            # 写接口应答成了登录页: 登录态已失效.
            raise self._login_lost()
        if not write_succeeded(result.status, result.body):
            code = write_error_code(result.body) if 200 <= result.status < 300 else None
            if code is not None:
                # 站点收到了请求、按业务拒绝: 不是 HTTP 失败.
                logger.warning("javlibrary write rejected", reason=describe_write_error(code))
                raise ItemFailed(f"site_error_{int(code)}")
            raise ItemFailed(f"http_{result.status}")
