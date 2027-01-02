"""站点 Cookie: 导入、列出 (只有名字与有效期)、测试登录.

cookie 值是凭据: 响应与日志都不含值, 日志只写站点名与数量.
"""

from __future__ import annotations

import time
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query, Request

from ... import failures  # (fork)
from ...account_keys import account_key, split_account_key  # (fork) 多账号
from ...config import SiteConfig
from ...config.clear_guard import CLEAR_CONFIRM_KEY  # (fork)
from ...config.manager import SiteAccount  # (fork)
from ...connections.checks import TRIGGER_MANUAL, record_check
from ...connections.log import LOGGED_IN, TRIGGER_LOGIN, connection_log  # (fork)
from ...connections.notify import announce_connections_changed  # (fork)
from ...crawlers.base import Crawler
from ...crawlers.login_probe import LoginState, LoginUnknownReason, check_login
from ...crawlers.registry import registry
from ...handlers.rescue_failures import schedule_recovered_retries  # (fork)
from ...net.cookie_import import CookieImportError, cookie_status, import_cookies, site_hosts
from ...net.corner_window import CornerCode, corner_code_of
from ...net.errors import BROWSER_PAUSED_DETAIL  # (fork)
from ...net.login_window import LoginCookie, LoginWindowStatus
from ...net.proxy_pool import has_other_accounts, login_exit  # (fork)
from ...net.site_session import account_bound  # (fork)
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    CookieImportRequest,
    CookieImportResponse,
    CookieItemResponse,
    CookieListResponse,
    CookieSkippedResponse,
    CookieTestResponse,
    CornerWindowOpenResponse,
    LoginCircuitResponse,
    LoginWindowResponse,
)
from .config import request_origin, save_config_patch

logger = structlog.get_logger()

router = APIRouter(prefix="/config/sites", tags=["config"])

AccountQuery = Annotated[str | None, Query(description="(fork) 多账号站的其他账号名; 不给是主账号")]


def _site_config(config: ConfigDep, site: str) -> SiteConfig:
    configs = config.hot.scraping.site_config
    cls = registry.get(site)
    if cls is None or site not in configs:
        raise HTTPException(status_code=404, detail=f"unknown site: {site}")
    return configs[site]


def _entry(cfg: SiteConfig, account: str | None) -> SiteConfig | SiteAccount:
    """(fork) 多账号站: ``account`` 给了就是那个账号的设置, 没给是站点自己的 (主账号)."""
    if account is None:
        return cfg
    if account not in cfg.accounts:
        raise HTTPException(status_code=404, detail=f"unknown account: {account}")
    return cfg.accounts[account]


def _items(cfg: SiteConfig | SiteAccount, now: float) -> list[CookieItemResponse]:
    return [
        CookieItemResponse(
            name=name, expires=cfg.cookie_expires.get(name), status=cookie_status(cfg.cookie_expires.get(name), now)
        )
        for name in cfg.cookie
    ]


async def _store_cookies(
    site: str,
    account: str | None,
    cfg: SiteConfig,
    cookies: list[LoginCookie],
    mode: str,
    config: ConfigDep,
    runtime: RuntimeDep,
    repo: RepoDep,
    origin: dict[str, str] | None = None,  # (fork) 保存日志记来源 (``config.py::request_origin``)
) -> None:
    """把 (名, 值, 过期时间) 存进该站设置: ``merge`` 保留旧项, ``replace`` 清掉旧项与旧过期记录."""
    entry = _entry(cfg, account)
    cookie = dict(entry.cookie) if mode == "merge" else {}
    expires = dict(entry.cookie_expires) if mode == "merge" else {}
    for name, value, expiry in cookies:
        cookie[name] = value
        if expiry is None:
            expires.pop(name, None)
        else:
            expires[name] = expiry
    whole = cfg.model_dump(mode="json")
    (whole if account is None else whole["accounts"][account]).update(cookie=cookie, cookie_expires=expires)
    patch: dict[str, Any] = {"scraping": {"site_config": {site: whole}}}
    if mode != "merge":  # (fork) 用户选了「替换」: 清掉旧项是他的本意 (``config/clear_guard.py``)
        owner = f"scraping.site_config.{site}" + (f".accounts.{account}" if account is not None else "")
        patch[CLEAR_CONFIRM_KEY] = [f"{owner}.cookie"]
    await save_config_patch(patch, config, runtime, repo, origin=origin)


@router.get("/{site}/cookies", response_model=CookieListResponse)
async def list_cookies(site: str, config: ConfigDep, account: AccountQuery = None) -> CookieListResponse:
    cfg = _entry(_site_config(config, site), account)
    cls = registry.get(site)
    has_form = cls is not None and cls.profile().login_form is not None
    return CookieListResponse(items=_items(cfg, time.time()), has_login_form=has_form)


@router.post("/{site}/cookies/import", response_model=CookieImportResponse)
async def import_site_cookies(
    site: str,
    req: CookieImportRequest,
    request: Request,
    config: ConfigDep,
    runtime: RuntimeDep,
    repo: RepoDep,
    account: AccountQuery = None,
) -> CookieImportResponse:
    cfg = _site_config(config, site)
    _entry(cfg, account)
    key = account_key(site, account)
    cls = registry.get(site)
    assert cls is not None
    profile = cls.profile()
    hosts = site_hosts([cfg.base_url, profile.base_url, *profile.urls])
    try:
        result = import_cookies(req.text, hosts)
    except CookieImportError as exc:
        logger.warning("cookie import rejected", site=site, code=exc.code)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await _store_cookies(
        site,
        account,
        cfg,
        [(c.name, c.value, c.expires) for c in result.cookies],
        req.mode,
        config,
        runtime,
        repo,
        request_origin(request),
    )
    # 导入的值与原来完全相同时配置没变化, 重建不会重置会话: 导入 = 用户重新给了 cookie, 一律解除熔断.
    suspended_until = None
    if runtime.sessions is not None:
        runtime.sessions.release_login(key)
        suspended_until = runtime.sessions.suspension(key)  # 账号停用不因导入解除
    connection_log().forget_failure(key)  # (fork) 状态页不再按旧 cookie 的结果显示未登录、已暂停
    await announce_connections_changed(runtime.event_bus)
    logger.info(
        "site cookies imported",
        site=key,
        mode=req.mode,
        imported=len(result.cookies),
        skipped=len(result.skipped),
    )
    now = time.time()
    return CookieImportResponse(
        imported=[
            CookieItemResponse(name=c.name, expires=c.expires, status=cookie_status(c.expires, now))
            for c in result.cookies
        ],
        skipped=[CookieSkippedResponse(name=s.name, domain=s.domain, reason=s.reason) for s in result.skipped],
        suspended_until=suspended_until,
    )


@router.post("/{site}/cookies/test", response_model=CookieTestResponse)
async def test_site_login(
    site: str, config: ConfigDep, runtime: RuntimeDep, account: AccountQuery = None
) -> CookieTestResponse:
    """用该站当前的请求栈取一个登录后才不同的页面. 结论只有三种: 已登录 / 未登录 / 无法判断 (``state`` 为 ``unknown``)."""
    entry = _entry(_site_config(config, site), account)
    if isinstance(entry, SiteAccount) and not entry.enabled:
        raise HTTPException(status_code=409, detail="account_disabled")
    if account is not None and login_exit(config.hot, site, account) is None:
        raise HTTPException(status_code=422, detail="unknown_exit")
    key = account_key(site, account)
    cls = registry.get(site)
    assert cls is not None
    probe = cls.profile().login_probe
    if probe is None:
        return CookieTestResponse(state=None, reason=LoginUnknownReason.UNSUPPORTED)
    suspended_until = runtime.sessions.suspension(key) if runtime.sessions is not None else None
    if suspended_until is not None:
        # 账号停用期间不再往站点发任何请求 (测试登录也是请求), 也不解除熔断.
        return CookieTestResponse(state=None, reason=LoginUnknownReason.SUSPENDED, suspended_until=suspended_until)
    crawler = await runtime.factory.get(site)
    if not isinstance(crawler, Crawler):
        return CookieTestResponse(state=None, reason=LoginUnknownReason.UNSUPPORTED)
    if not (crawler.cookies if account is None else entry.cookie):
        return CookieTestResponse(state=LoginState.UNKNOWN, reason=LoginUnknownReason.NO_COOKIE)
    with account_bound(key):
        result = await check_login(crawler.client, probe, crawler.base_url, crawler.cookies, crawler.headers)
    logger.info("site login tested", site=key, state=result.state, marker=result.marker, reason=result.reason)
    record_check(key, TRIGGER_MANUAL, result)  # 状态页的最近检查记录
    if result.state is LoginState.LOGGED_IN and runtime.sessions is not None:
        runtime.sessions.release_login(key)  # 测试确认已登录: 解除熔断
    return CookieTestResponse(
        state=result.state,
        reason=result.reason,
        failure=result.failure,
        url=result.url,
        marker=result.marker,
        sent_cookies=result.sent_cookies,
    )


def _circuit(runtime: RuntimeDep, site: str, account: str | None = None) -> LoginCircuitResponse:
    key = account_key(site, account)
    session = runtime.sessions.get(key) if runtime.sessions is not None else None
    # 只在恢复时间之前算停用; 到期后等探测, 不再报停用 (也不再拒绝重试).
    until = runtime.sessions.suspension(key) if runtime.sessions is not None else None
    if session is not None and until is not None:
        return LoginCircuitResponse(
            site=site,
            open=True,
            detail="account_suspended",
            since=session.suspended_at,
            suspended_until=until,
        )
    if session is None or not session.circuit_open():
        return LoginCircuitResponse(site=site, open=False)
    # 只返回固定的原因类别: 插件来源给的 detail 文本不受控, 可能带着请求里的值.
    detail = "logged_out" if (session.login_lost_detail or "").startswith("logged_out:") else "login_required"
    return LoginCircuitResponse(site=site, open=True, detail=detail, since=session.login_lost_at)


@router.get("/{site}/login-circuit", response_model=LoginCircuitResponse)
async def get_login_circuit(
    site: str, config: ConfigDep, runtime: RuntimeDep, account: AccountQuery = None
) -> LoginCircuitResponse:
    """登录失效熔断的当前状态."""
    _entry(_site_config(config, site), account)
    return _circuit(runtime, site, account)


@router.post("/{site}/login-circuit/retry", response_model=LoginCircuitResponse)
async def retry_login_circuit(
    site: str, config: ConfigDep, runtime: RuntimeDep, force: bool = False, account: AccountQuery = None
) -> LoginCircuitResponse:
    """手动解除熔断, 之后的刮削重新发请求; 再撞登录墙会重新熔断. 更新该站 cookie 设置时同样自动解除.

    账号被站点临时停用时 (恢复时间前) 一律拒绝 (409), 因为再请求只会延长停用; 明知如此要强行放行传 ``force=true``
    (清除停用记录, 下一个请求当探测, 又遇停用页会按新的恢复时间重新熔断).
    """
    _entry(_site_config(config, site), account)
    key = account_key(site, account)
    if runtime.sessions is not None:
        until = runtime.sessions.suspension(key)
        if until is not None and not force:
            raise HTTPException(
                status_code=409,
                detail={"code": "account_suspended", "suspended_until": until},
            )
        if force:
            runtime.sessions.clear_suspension(key)
        runtime.sessions.release_login(key)
    return _circuit(runtime, site, account)


@router.post("/{site}/corner-window/open", response_model=CornerWindowOpenResponse)
async def open_corner_window(
    site: str, config: ConfigDep, runtime: RuntimeDep, repo: RepoDep
) -> CornerWindowOpenResponse:
    """(fork) 告警栏横幅上的「打开验证窗口」: 在屏幕角落开小窗过该站的人机验证, 过了或超时才返回 (最长为设置里的时限).

    该站不归角落小窗管、角落小窗没启用或本机开不了窗 (非 Windows、没装 camoufox) 时 409 ``corner_window_unavailable``.
    """
    _site_config(config, site)
    pool = runtime.browser
    corner = pool.corner if pool is not None else None
    if pool is None or corner is None or not corner.handles(site):
        raise HTTPException(status_code=409, detail="corner_window_unavailable")
    crawler = await runtime.factory.get(site)
    base_url = getattr(crawler, "base_url", None)
    if not isinstance(base_url, str) or not base_url:
        raise HTTPException(status_code=409, detail="corner_window_unavailable")
    result = await pool.open_corner_window(site, base_url.rstrip("/") + "/")
    if result is None:
        raise HTTPException(status_code=409, detail="corner_window_unavailable")
    _html, failure = result
    if failure is None:
        await _requeue_waiting(repo, config, site)
        return CornerWindowOpenResponse(site=site, passed=True)
    code = corner_code_of(failure)
    return CornerWindowOpenResponse(site=site, passed=False, code=str(code or CornerCode.PROFILE_BUSY))


async def _requeue_waiting(repo: RepoDep, config: ConfigDep, site: str) -> None:
    """(fork) 过了验证: 等确认期间记进兜底站失败表的片 (``browser_paused``) 马上排补抓, 不用等退避时间. 出错不影响「已通过」."""
    if not config.hot.scraping.rescue_auto_retry:
        return
    try:
        with failures.watch("rescue_after_corner", "过了验证后没能马上排上补抓"):
            await schedule_recovered_retries(repo, config.hot, site, reason=BROWSER_PAUSED_DETAIL)
    except Exception:
        logger.warning("requeue after corner window failed", site=site, exc_info=True)


# -- 登录窗口 ------------------------------------------------------------------


def _login_response(status: LoginWindowStatus) -> LoginWindowResponse:
    return LoginWindowResponse(
        site=split_account_key(status.site)[0],
        state=status.state,
        started_at=status.started_at,
        finished_at=status.finished_at,
        reason=status.reason,
        cookie_names=list(status.cookie_names),
    )


def _login_form_site(config: ConfigDep, site: str, account: str | None) -> SiteConfig:
    cfg = _site_config(config, site)
    _entry(cfg, account)
    cls = registry.get(site)
    assert cls is not None
    if cls.profile().login_form is None or cls.profile().login_probe is None:
        raise HTTPException(status_code=422, detail="login_form_unsupported")
    return cfg


@router.get("/{site}/login", response_model=LoginWindowResponse)
async def get_login_window(
    site: str, config: ConfigDep, runtime: RuntimeDep, account: AccountQuery = None
) -> LoginWindowResponse:
    """登录窗口的当前状态 (界面每 2 秒轮询)."""
    _login_form_site(config, site, account)
    return _login_response(runtime.login_windows.status(account_key(site, account)))


@router.post("/{site}/login", response_model=LoginWindowResponse)
async def start_login_window(
    site: str, config: ConfigDep, runtime: RuntimeDep, repo: RepoDep, account: AccountQuery = None
) -> LoginWindowResponse:
    """弹出浏览器窗口, 用设置里的账号密码自动填写并登录. 已有窗口在跑时返回它的状态.

    成功后该站 cookie 以合并方式存进设置并解除登录熔断.
    """
    cfg = _login_form_site(config, site, account)
    entry, key = _entry(cfg, account), account_key(site, account)
    cls = registry.get(site)
    assert cls is not None
    profile = cls.profile()
    form, probe = profile.login_form, profile.login_probe
    assert form is not None and probe is not None
    if not entry.login_username or not entry.login_password:
        raise HTTPException(status_code=422, detail="missing_credentials")
    suspended_until = runtime.sessions.suspension(key) if runtime.sessions is not None else None
    if suspended_until is not None:
        # 账号停用期间不再往站点发任何请求 (登录也是请求).
        raise HTTPException(status_code=409, detail={"code": "account_suspended", "suspended_until": suspended_until})

    base_url = (cfg.base_url or profile.base_url).rstrip("/")
    proxy = (cfg.proxy or config.hot.network.proxy) if cfg.use_proxy else None
    if account is not None or has_other_accounts(
        config.hot, site
    ):  # (fork) 多账号: 与这个账号刮削时同一个出口, 登录态绑定 IP
        exit_spec = login_exit(config.hot, site, account)
        if exit_spec is None:
            raise HTTPException(status_code=422, detail="unknown_exit")
        proxy = exit_spec.proxy

    async def on_success(cookies: list[LoginCookie]) -> None:
        # 成功时重新读设置: 窗口开着的这段时间用户可能改过别的项.
        await _store_cookies(site, account, _site_config(config, site), cookies, "merge", config, runtime, repo)
        if runtime.sessions is not None:
            runtime.sessions.release_login(key)
        # (fork) 窗口按测试登录同一套标记判定了已登录: 记一次「已登录」, 状态页不必等下一次定时检查才翻过来;
        # 状态都写好之后再通知界面重新取状态页.
        connection_log().observe(key, TRIGGER_LOGIN, LOGGED_IN)
        await announce_connections_changed(runtime.event_bus)
        logger.info("site cookies saved from login window", site=key, count=len(cookies))

    status = runtime.login_windows.start(
        key,
        login_url=base_url + form.path,
        form=form,
        probe=probe,
        username=entry.login_username,
        password=entry.login_password,
        hosts=site_hosts([cfg.base_url, profile.base_url, *profile.urls]),
        profile_dir=config.cold.data_dir / "browser-profiles" / key,
        proxy=proxy,
        on_success=on_success,
    )
    return _login_response(status)


@router.delete("/{site}/login", response_model=LoginWindowResponse)
async def cancel_login_window(
    site: str, config: ConfigDep, runtime: RuntimeDep, account: AccountQuery = None
) -> LoginWindowResponse:
    """关闭登录窗口 (没有在跑的窗口时什么也不做)."""
    _login_form_site(config, site, account)
    return _login_response(await runtime.login_windows.cancel(account_key(site, account)))
