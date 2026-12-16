"""JavLibrary 站点读写: ``SyncGateway`` 协议与基于爬虫请求栈的实现.

读取走 ``HttpClient.get_html`` (需要时经 solver 渲染); 写入走 ``HttpClient.post_form_via_solver`` (带登录 cookie 时复用 solver 的 Cloudflare clearance 直连, solver 自己不转发 cookie; 站点前有 Cloudflare,
直连 POST 是 403). 每个请求前过一遍站点总闸 (账号停用 / 登录熔断 / 请求预算), 与刮削共用同一份预算.
异常只有两种: ``SyncStopped`` (整体停) 与 ``ItemFailed`` (这部失败); 日志与异常里不含 cookie 与页面原文.
"""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

import structlog

from ..crawlers.base import guard_site_access
from ..net.errors import FailureReason, SourceError
from ..net.site_session import BUDGET_EXHAUSTED_DETAIL
from .errors import ItemFailed, StopReason, SyncStopped
from .parse import (
    DetailState,
    ListKind,
    ListPage,
    NotAListPage,
    SearchHit,
    parse_detail_state,
    parse_list_page,
    parse_search_result,
)
from .plan import StateKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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

    async def write(self, kind: StateKind, ajax_id: str, *, add: bool) -> None: ...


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
        html = await self._guarded(url, lambda: self._client.get_html(url))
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
        return state

    async def search(self, number: str) -> SearchHit:
        url = f"{self._base}/cn/vl_searchbyid.php?keyword={quote(number)}"
        html = await self._guarded(url, lambda: self._client.get_html(url))
        return parse_search_result(html, number)

    async def write(self, kind: StateKind, ajax_id: str, *, add: bool) -> None:
        if not FAVORITE_TYPE_VERIFIED:
            raise SyncStopped(StopReason.PARAMS_UNVERIFIED)
        url = f"{self._base}{_ADD_PATH if add else _REMOVE_PATH}"
        data = {"type": str(FAVORITE_TYPE[kind.value]), "targetid": ajax_id}
        result = await self._guarded(url, lambda: self._client.post_form_via_solver(url, data=data))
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
