"""站点 Cookie: 导入、列出 (只有名字与有效期)、测试登录.

cookie 值是凭据: 响应与日志都不含值, 日志只写站点名与数量.
"""

from __future__ import annotations

import time

import structlog
from fastapi import APIRouter, HTTPException

from ...config import SiteConfig
from ...crawlers.base import Crawler
from ...crawlers.login_probe import LoginState, LoginUnknownReason, check_login
from ...crawlers.registry import registry
from ...net.cookie_import import CookieImportError, cookie_status, import_cookies, site_hosts
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    CookieImportRequest,
    CookieImportResponse,
    CookieItemResponse,
    CookieListResponse,
    CookieSkippedResponse,
    CookieTestResponse,
)
from .config import save_config_patch

logger = structlog.get_logger()

router = APIRouter(prefix="/config/sites", tags=["config"])


def _site_config(config: ConfigDep, site: str) -> SiteConfig:
    configs = config.hot.scraping.site_config
    cls = registry.get(site)
    if cls is None or site not in configs:
        raise HTTPException(status_code=404, detail=f"unknown site: {site}")
    return configs[site]


def _items(cfg: SiteConfig, now: float) -> list[CookieItemResponse]:
    return [
        CookieItemResponse(
            name=name, expires=cfg.cookie_expires.get(name), status=cookie_status(cfg.cookie_expires.get(name), now)
        )
        for name in cfg.cookie
    ]


@router.get("/{site}/cookies", response_model=CookieListResponse)
async def list_cookies(site: str, config: ConfigDep) -> CookieListResponse:
    return CookieListResponse(items=_items(_site_config(config, site), time.time()))


@router.post("/{site}/cookies/import", response_model=CookieImportResponse)
async def import_site_cookies(
    site: str, req: CookieImportRequest, config: ConfigDep, runtime: RuntimeDep, repo: RepoDep
) -> CookieImportResponse:
    cfg = _site_config(config, site)
    cls = registry.get(site)
    assert cls is not None
    profile = cls.profile()
    hosts = site_hosts([cfg.base_url, profile.base_url, *profile.urls])
    try:
        result = import_cookies(req.text, hosts)
    except CookieImportError as exc:
        logger.warning("cookie import rejected", site=site, code=exc.code)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    cookie = dict(cfg.cookie) if req.mode == "merge" else {}
    expires = dict(cfg.cookie_expires) if req.mode == "merge" else {}
    for item in result.cookies:
        cookie[item.name] = item.value
        if item.expires is None:
            expires.pop(item.name, None)
        else:
            expires[item.name] = item.expires
    patch = {
        "scraping": {
            "site_config": {site: {**cfg.model_dump(mode="json"), "cookie": cookie, "cookie_expires": expires}}
        }
    }
    await save_config_patch(patch, config, runtime, repo)
    logger.info(
        "site cookies imported",
        site=site,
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
    )


@router.post("/{site}/cookies/test", response_model=CookieTestResponse)
async def test_site_login(site: str, config: ConfigDep, runtime: RuntimeDep) -> CookieTestResponse:
    """用该站当前的请求栈取一个登录后才不同的页面. 结论只有三种: 已登录 / 未登录 / 无法判断 (``state`` 为 ``unknown``)."""
    _site_config(config, site)
    cls = registry.get(site)
    assert cls is not None
    probe = cls.profile().login_probe
    if probe is None:
        return CookieTestResponse(state=None, reason=LoginUnknownReason.UNSUPPORTED)
    crawler = await runtime.factory.get(site)
    if not isinstance(crawler, Crawler):
        return CookieTestResponse(state=None, reason=LoginUnknownReason.UNSUPPORTED)
    if not crawler.cookies:
        return CookieTestResponse(state=LoginState.UNKNOWN, reason=LoginUnknownReason.NO_COOKIE)
    result = await check_login(crawler.client, probe, crawler.base_url, crawler.cookies, crawler.headers)
    logger.info("site login tested", site=site, state=result.state, marker=result.marker, reason=result.reason)
    return CookieTestResponse(
        state=result.state,
        reason=result.reason,
        failure=result.failure,
        url=result.url,
        marker=result.marker,
        sent_cookies=result.sent_cookies,
    )
