"""(fork, Q501) 界面配对. 判定与存储见 ``api/ui_session.py``."""

import asyncio
import base64
import hashlib
from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException, Request, Response
from starlette.responses import HTMLResponse

from ...config.access import is_loopback_client
from ...db.ui_session_models import UiSession
from ...events import Event, EventType
from ..client_access import remote_client_host, scope_client_host
from ..deps import RuntimeDep
from ..human_only import e2e_mode
from ..middleware import _COOKIE_MAX_AGE, API_TOKEN_COOKIE
from ..models.ui_session import (
    UiApproveRequest,
    UiApproveResponse,
    UiLaunchRequest,
    UiLaunchResponse,
    UiPairBody,
    UiPairClaimResponse,
    UiPairRequestResponse,
    UiPairResponse,
    UiRevokeResponse,
    UiSessionItem,
    UiSessionList,
    UiSessionStatus,
)
from ..spa import _default_dist
from ..ui_session import PairingError, Status, header_token, same_origin, ui_verdict

logger = structlog.get_logger("amane.ui_session")

router = APIRouter(prefix="/ui-session", tags=["ui-session"])

LAUNCH_HEADER = "x-amane-launch"
_PENDING_PATH = "/api/ui-session"


def _require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(status_code=403, detail="只接受本页面发来的请求")


def _label(user_agent: str) -> str:
    """浏览器摘要, 给人认设备用: 「Chrome · Windows」."""
    agent = user_agent[:300]
    marks = (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
    browser = next((name for mark, name in marks if mark in agent), "浏览器")
    systems = (
        ("Android", "Android"),
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Windows", "Windows"),
        ("Mac OS X", "macOS"),
        ("Linux", "Linux"),
    )
    system = next((name for mark, name in systems if mark in agent), "")
    return f"{browser} · {system}" if system else browser


def _set_session_cookie(request: Request, response: Response, secret: str, expires_at: datetime) -> None:
    response.set_cookie(
        request.app.state.runtime.ui_sessions.cookie_name,
        secret,
        max_age=max(0, int((expires_at - datetime.now(UTC)).total_seconds())),
        path="/api",
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )


def _launch_available(request: Request) -> bool:
    cold = request.app.state.runtime.config.cold
    return cold.ui_launch and is_loopback_client(scope_client_host(request.scope))


@router.get("")
async def get_ui_session(request: Request, response: Response, runtime: RuntimeDep) -> UiSessionStatus:
    """这个浏览器配对了没有; 配对了的给请求头令牌."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    service = runtime.ui_sessions
    base = UiSessionStatus(paired=False, launch_available=_launch_available(request), required=not e2e_mode())
    secret = request.cookies.get(service.cookie_name)
    if not secret or not same_origin(request):
        return base
    status, row = service.lookup(secret)
    if status is not Status.OK or row is None:
        return base
    if await service.renew(row):
        _set_session_cookie(request, response, secret, row.expires_at)
    return base.model_copy(
        update={
            "paired": True,
            "header_token": header_token(secret),
            "session_id": row.id,
            "label": row.label,
            "expires_at": row.expires_at,
        }
    )


@router.post("/launch", status_code=202)
async def launch_pairing(
    request: Request, runtime: RuntimeDep, req: Annotated[UiLaunchRequest, Body()]
) -> UiLaunchResponse:
    """让后端打开本机默认浏览器去配对. 一次性码只在那个网址里, 响应不含."""
    if not runtime.config.cold.ui_launch:
        raise HTTPException(status_code=404, detail="这台服务没开本机拉起配对 (AMANE_UI_LAUNCH=off)")
    if not is_loopback_client(scope_client_host(request.scope)):
        raise HTTPException(status_code=403, detail="只能在运行本服务的电脑上发起; 别的设备请用配对码")
    if request.headers.get(LAUNCH_HEADER) != "1":
        raise HTTPException(status_code=403, detail="缺少请求头 X-Amane-Launch: 1")
    _require_same_origin(request)
    service = runtime.ui_sessions
    try:
        nonce = service.new_nonce()
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    server = request.scope.get("server") or ("", 8000)
    url = f"http://{req.host_hint}:{server[1]}/api/ui-session/landing#n={nonce}"  # 端口是后端自己的, 别的程序占不了
    try:
        opened = await asyncio.to_thread(service.opener, url)
    except Exception as exc:
        logger.warning("pairing page not opened", error=type(exc).__name__)
        opened = False
    if not opened:
        service.drop_nonce(nonce)
        raise HTTPException(status_code=409, detail="没能打开浏览器, 请改用配对码")
    return UiLaunchResponse(opened=True)


_SCRIPT = """
(async () => {
  const out = document.getElementById("out");
  const nonce = new URLSearchParams(location.hash.slice(1)).get("n");
  history.replaceState(null, "", location.pathname);
  if (!nonce) { out.textContent = "链接里没有配对码, 请从 Amane 页面重新发起."; return; }
  const resp = await fetch("pair", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({nonce}),
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) { out.textContent = body.detail || ("配对失败 (" + resp.status + ")"); return; }
  if (body.next) { location.replace(body.next); return; }
  out.textContent = "已配对. 回到原来的 Amane 页面即可, 这一页可以关掉.";
})();
"""
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
_LANDING = (
    '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Amane 配对</title></head>'
    f'<body><p id="out">正在配对…</p><script>{_SCRIPT}</script></body></html>'
)
_LANDING_HEADERS = {
    "Content-Security-Policy": f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; connect-src 'self'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@router.get("/landing", response_class=HTMLResponse)
async def pairing_landing() -> HTMLResponse:
    return HTMLResponse(_LANDING, headers=_LANDING_HEADERS)


@router.post("/pair")
async def pair(
    request: Request, response: Response, runtime: RuntimeDep, req: Annotated[UiPairBody, Body()]
) -> UiPairResponse:
    """用一次性码换会话 cookie (配对页调)."""
    _require_same_origin(request)
    try:
        secret, row = await runtime.ui_sessions.redeem(
            req.nonce,
            label=_label(request.headers.get("user-agent", "")),
            client=remote_client_host(request.scope),
        )
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    _set_session_cookie(request, response, secret, row.expires_at)
    if runtime.api_token is not None:  # 码本身就证明是本机拉起的, 顺带登录
        response.set_cookie(
            API_TOKEN_COOKIE,
            runtime.api_token,
            max_age=_COOKIE_MAX_AGE,
            path="/api",
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    return UiPairResponse(next="/" if (_default_dist() / "index.html").is_file() else None)


@router.post("/requests", status_code=201)
async def create_pair_request(request: Request, response: Response, runtime: RuntimeDep) -> UiPairRequestResponse:
    """本设备申请配对: 返回 6 位码, 到一台已配对的浏览器里输入它."""
    _require_same_origin(request)
    service = runtime.ui_sessions
    label = _label(request.headers.get("user-agent", ""))
    client = remote_client_host(request.scope)
    try:
        secret, pending = service.create_request(label=label, client=client)
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    seconds = service.request_seconds_left(pending)
    response.set_cookie(
        service.pending_cookie_name,
        secret,
        max_age=seconds,
        path=_PENDING_PATH,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    await runtime.event_bus.broadcast(  # 广播里不带码
        Event(
            type=EventType.LOG,
            data={
                "type": "ui_session.requested",
                "id": pending.id,
                "label": label,
                "client": client,
                "at": datetime.now(UTC).isoformat(),
            },
        )
    )
    return UiPairRequestResponse(code=pending.code, expires_in=seconds)


@router.post("/requests/claim")
async def claim_pair_request(request: Request, response: Response, runtime: RuntimeDep) -> UiPairClaimResponse:
    """申请方轮询: 批准了就发会话 cookie."""
    _require_same_origin(request)
    service = runtime.ui_sessions
    secret = request.cookies.get(service.pending_cookie_name)
    if not secret:
        raise HTTPException(status_code=403, detail="这个浏览器没有发起过配对申请")
    try:
        issued = await service.claim(secret, client=remote_client_host(request.scope))
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    if issued is None:
        response.status_code = 202
        return UiPairClaimResponse(pending=True)
    session_secret, row = issued
    response.delete_cookie(service.pending_cookie_name, path=_PENDING_PATH)
    _set_session_cookie(request, response, session_secret, row.expires_at)
    return UiPairClaimResponse(pending=False)


@router.post("/approve")
async def approve_pair_request(
    request: Request, runtime: RuntimeDep, req: Annotated[UiApproveRequest, Body()]
) -> UiApproveResponse:
    try:
        approved = runtime.ui_sessions.approve(req.code, ui_verdict(request).session_id or 0)
    except PairingError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    logger.info("ui pairing approved", client=approved.client, label=approved.label)
    return UiApproveResponse(label=approved.label, client=approved.client)


def _item(row: UiSession, current: int | None) -> UiSessionItem:
    assert row.id is not None
    return UiSessionItem(
        id=row.id,
        label=row.label,
        client=row.client,
        via=row.via,
        issued_at=row.issued_at,
        last_seen_at=row.last_seen_at,
        expires_at=row.expires_at,
        current=row.id == current,
    )


@router.get("/sessions")
async def list_ui_sessions(request: Request, runtime: RuntimeDep) -> UiSessionList:
    service = runtime.ui_sessions
    secret = request.cookies.get(service.cookie_name)
    current = service.lookup(secret)[1] if secret else None
    rows = sorted(service.list_sessions(), key=lambda r: r.last_seen_at, reverse=True)
    return UiSessionList(items=[_item(row, current.id if current else None) for row in rows])


@router.delete("/sessions/{session_id}", status_code=204)
async def revoke_ui_session(session_id: int, runtime: RuntimeDep) -> None:
    if not await runtime.ui_sessions.revoke(session_id):
        raise HTTPException(status_code=404, detail="没有这个已配对的浏览器")


@router.post("/sessions/revoke-others")
async def revoke_other_ui_sessions(request: Request, runtime: RuntimeDep) -> UiRevokeResponse:
    return UiRevokeResponse(revoked=await runtime.ui_sessions.revoke_others(ui_verdict(request).session_id))
