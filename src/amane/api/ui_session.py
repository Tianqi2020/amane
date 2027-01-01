"""(fork, Q501) 界面专属凭据: 配对过的浏览器拿会话 cookie (HttpOnly) 和请求头令牌, 两样都对才算界面.

脚本能随便带 ``Origin`` / ``Sec-Fetch-Site`` 这类请求头, 所以它们不再说明是谁; 判定只看这里核过的凭据.
签发只有两条路: 后端拉起本机浏览器 (一次性码放在网址 ``#`` 后面), 或已配对的界面输入新设备显示的 6 位码.
库里只存会话密钥的哈希; 配对码与一次性码只在内存里, 不进日志. 约定见 ``docs/dev/api.md``「界面专属凭据」.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import webbrowser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import structlog
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection

from .. import failures
from ..db.ui_session_models import UiSession
from ..operator_context import classify

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.types import ASGIApp, Receive, Scope, Send

    from ..config.manager import AccessConfig
    from ..db.repository import Repository
    from .access_generation import AccessGeneration

logger = structlog.get_logger("amane.ui_session")

HEADER_TOKEN: Final = "x-amane-ui-token"
STATE_KEY: Final = "amane_ui"
_HEADER_INFO: Final = b"amane-ui-header-v1"
_TOUCH_EVERY: Final = timedelta(minutes=10)
_RENEW_EVERY: Final = timedelta(days=1)


def _open_url(url: str) -> bool:
    return webbrowser.open(url)


def _now() -> datetime:
    return datetime.now(UTC)


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def header_token(secret: str) -> str:
    """请求头令牌: 由会话密钥算出, 只给同源页面. 同一主机别的端口的网页会附带 cookie, 但算不出也读不到它."""
    mac = hmac.new(secret.encode(), _HEADER_INFO, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


class Status(StrEnum):
    OK = "ok"
    MISSING = "missing"
    INVALID = "invalid"
    EXPIRED = "expired"
    REVOKED = "revoked"
    BAD_SOURCE = "bad_source"


@dataclass(frozen=True, slots=True)
class UiVerdict:
    status: Status
    session_id: int | None = None


class PairingError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(slots=True)
class _Nonce:
    expires: float
    session_id: int | None = None
    used: bool = False
    compromised: bool = False
    """用过之后又被用了一次: 哪怕第一次的会话还在签发中, 签完也要作废."""


@dataclass(slots=True)
class PairRequest:
    id: int
    code: str
    secret_hash: str
    label: str
    client: str | None
    expires: float
    approved_by: int | None = None


class UiSessionService:
    """会话在库里, 启动时载入内存; 一次性码与配对申请只在内存 (重启就丢, 本来就短命)."""

    def __init__(
        self,
        repo: Repository,
        settings: Callable[[], AccessConfig],
        data_dir: Path,
        *,
        generation: AccessGeneration,
        now: Callable[[], datetime] = _now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._settings = settings
        self._generation = generation
        self._compromised: set[int] = set()
        self.retract: Callable[[frozenset[int]], Awaitable[None]] | None = None
        """配对链接被抢用时收回那些会话做过的事; 启动时接上 (``access_generation.retract_after_reuse``)."""
        self.organize_released_by: int | None = None
        """最后一次把整理从挡住改成放行的会话."""
        self.now = now
        self.monotonic = monotonic
        self.opener: Callable[[str], bool] = lambda url: _open_url(url)
        # 开发版和正式版在同一个主机名下: cookie 名按数据目录区分, 不互相覆盖
        instance = hashlib.sha256(str(data_dir.resolve()).encode()).hexdigest()[:8]
        self.cookie_name = f"amane_ui_session_{instance}"
        self.pending_cookie_name = f"amane_ui_pending_{instance}"
        self._sessions: dict[str, UiSession] = {}
        self._nonces: dict[str, _Nonce] = {}
        self._requests: dict[int, PairRequest] = {}
        self._next_request = 0
        self._last_launch: float | None = None
        self._failures: list[float] = []
        self._locked_until = 0.0

    # --- 会话 ---

    async def load(self) -> None:
        rows = await self._repo.list_ui_sessions(now=self.now())
        self._sessions = {row.secret_hash: row for row in rows}

    async def issue(self, *, label: str, via: str, client: str | None = None) -> tuple[str, UiSession]:
        secret = secrets.token_urlsafe(32)
        now = self.now()
        row = await self._repo.save_ui_session(
            UiSession(
                secret_hash=_digest(secret),
                via=via,
                label=label,
                client=client,
                issued_at=now,
                last_seen_at=now,
                renewed_at=now,
                expires_at=now + timedelta(days=self._settings().ui_session_days),
            )
        )
        self._sessions[row.secret_hash] = row
        active = sorted(self.list_sessions(), key=lambda item: item.last_seen_at)
        for old in active[: max(0, len(active) - self._settings().ui_session_max)]:
            if old.id != row.id:
                await self._revoke(old)
        logger.info("ui session issued", session_id=row.id, via=via, client=client)
        return secret, row

    def lookup(self, secret: str) -> tuple[Status, UiSession | None]:
        row = self._sessions.get(_digest(secret))
        if row is None:
            return Status.INVALID, None
        if row.revoked_at is not None:
            return Status.REVOKED, row
        if row.expires_at <= self.now():
            return Status.EXPIRED, row
        return Status.OK, row

    def list_sessions(self) -> list[UiSession]:
        now = self.now()
        return [r for r in self._sessions.values() if r.revoked_at is None and r.expires_at > now]

    async def touch(self, row: UiSession) -> None:
        """最后使用时间: 每个会话最多 10 分钟写一次库; 写不进不挡请求."""
        now = self.now()
        if now - row.last_seen_at < _TOUCH_EVERY:
            return
        row.last_seen_at = now
        try:
            await self._repo.save_ui_session(row)
        except Exception:
            logger.warning("ui session last-seen not saved", session_id=row.id, exc_info=True)

    async def renew(self, row: UiSession) -> bool:
        """距上次续期超过一天就续; 续了返回 True (要重下 cookie)."""
        now = self.now()
        if now - row.renewed_at < _RENEW_EVERY:
            return False
        row.renewed_at = row.last_seen_at = now
        row.expires_at = now + timedelta(days=self._settings().ui_session_days)
        await self._repo.save_ui_session(row)
        return True

    async def _revoke(self, row: UiSession) -> None:
        row.revoked_at = self.now()
        async with self._generation.change() as generation:
            await self._repo.save_ui_session(row, generation=generation)
        logger.info("ui session revoked", session_id=row.id)

    async def revoke(self, session_id: int) -> bool:
        for row in self.list_sessions():
            if row.id == session_id:
                await self._revoke(row)
                return True
        return False

    async def revoke_others(self, keep: int | None) -> int:
        others = [row for row in self.list_sessions() if row.id != keep]
        for row in others:
            await self._revoke(row)
        return len(others)

    # --- 配对链接被抢用 ---

    async def _compromise(self, session_id: int) -> None:
        """作废它和它 (递归) 批准出来的会话, 收回它们开的无人模式和放行的整理."""
        chain = {session_id}
        while more := {
            row.id
            for row in self._sessions.values()
            if row.id is not None and row.id not in chain and row.via in {f"approve:{i}" for i in chain}
        }:
            chain |= more
        self._compromised |= chain
        self._requests = {k: v for k, v in self._requests.items() if v.approved_by not in self._compromised}
        for row in [r for r in self._sessions.values() if r.id in chain and r.revoked_at is None]:
            try:
                await self._revoke(row)
            except Exception as exc:  # 内存里已经作废
                failures.note("access:revoke", "作废配对没能写进库, 请到设置里核对", exc, threshold=1)
        await self._retract()

    async def _retract(self) -> None:
        if self.retract is not None:
            await self.retract(frozenset(self._compromised))

    async def settle(self, session_id: int | None) -> None:
        """放开类的写完之后调: 写的途中这个会话被判抢用, 再收回一次."""
        if session_id in self._compromised:
            await self._retract()

    async def note_organize_released(self, session_id: int | None) -> None:
        self.organize_released_by = session_id
        await self.settle(session_id)

    # --- 本机拉起 ---

    def _sweep(self) -> None:
        now = self.monotonic()
        # 用过的一次性码留到过期: 第二次使用要认得出来
        self._nonces = {k: v for k, v in self._nonces.items() if v.expires > now}
        self._requests = {k: v for k, v in self._requests.items() if v.expires > now}

    def new_nonce(self) -> str:
        self._sweep()
        settings = self._settings()
        now = self.monotonic()
        if self._last_launch is not None and now - self._last_launch < settings.ui_launch_interval_seconds:
            raise PairingError(429, "刚拉起过配对页, 稍等几秒再试")
        if sum(not n.used for n in self._nonces.values()) >= settings.ui_pending_limit:
            raise PairingError(429, "还有没用掉的配对链接, 过一会儿再试")
        self._last_launch = now
        nonce = secrets.token_urlsafe(16)
        self._nonces[nonce] = _Nonce(expires=now + settings.ui_launch_nonce_seconds)
        return nonce

    def drop_nonce(self, nonce: str) -> None:
        self._nonces.pop(nonce, None)

    async def redeem(self, nonce: str, *, label: str, client: str | None) -> tuple[str, UiSession]:
        self._sweep()
        entry = self._nonces.get(nonce)
        if entry is None:
            raise PairingError(410, "配对链接已过期, 请重新发起")
        reused = "这个配对链接用过了, 那次配对已作废, 请重新发起"
        if entry.used:
            entry.compromised = True
            if entry.session_id is not None:
                await self._compromise(entry.session_id)
            failures.note(
                "ui_session:nonce_reuse",
                "界面配对链接被重复使用, 已作废那次配对",
                "同一个配对链接用了两次",
                threshold=1,
                hint="到「设置 › 常规与显示 › 访问」核对已配对的浏览器, 并到修改记录里按那次配对查它改过什么; 设了访问令牌的请一并更换",
            )
            raise PairingError(409, reused)
        entry.used = True  # 先占住: 并发的第二个走上面的分支
        secret, row = await self.issue(label=label, via="launch", client=client)
        entry.session_id = row.id
        if entry.compromised and row.id is not None:
            await self._compromise(row.id)
            raise PairingError(409, reused)
        return secret, row

    # --- 已配对界面批准 ---

    def create_request(self, *, label: str, client: str | None) -> tuple[str, PairRequest]:
        self._sweep()
        settings = self._settings()
        waiting = [r for r in self._requests.values() if r.approved_by is None]
        if len(waiting) >= settings.ui_pending_limit:
            raise PairingError(429, "等待批准的配对申请太多, 过一会儿再试")
        taken = {r.code for r in self._requests.values()}
        code = f"{secrets.randbelow(10**6):06d}"
        while code in taken:
            code = f"{secrets.randbelow(10**6):06d}"
        secret = secrets.token_urlsafe(32)
        self._next_request += 1
        request = PairRequest(
            id=self._next_request,
            code=code,
            secret_hash=_digest(secret),
            label=label,
            client=client,
            expires=self.monotonic() + settings.ui_pair_request_minutes * 60,
        )
        self._requests[request.id] = request
        return secret, request

    def request_seconds_left(self, request: PairRequest) -> int:
        return max(0, int(request.expires - self.monotonic()))

    def approve(self, code: str, approver: int) -> PairRequest:
        """按码找申请 (不按编号挑, 免得点错). 时间窗里输错次数够了就锁一会儿."""
        self._sweep()
        settings = self._settings()
        now = self.monotonic()
        if now < self._locked_until:
            raise PairingError(429, "配对码输错太多次, 过一会儿再试")
        for request in self._requests.values():
            if request.approved_by is None and hmac.compare_digest(request.code, code):
                request.approved_by = approver
                return request
        window = settings.ui_approve_lock_minutes * 60
        self._failures = [*[t for t in self._failures if now - t < window], now]
        if len(self._failures) >= settings.ui_approve_max_failures:
            self._locked_until = now + window
            self._failures = []
        raise PairingError(404, "没有这个配对码, 核对那台设备上显示的 6 位数字")

    async def claim(self, secret: str, *, client: str | None) -> tuple[str, UiSession] | None:
        """``None`` = 还没批准."""
        self._sweep()
        digest = _digest(secret)
        request = next((r for r in self._requests.values() if r.secret_hash == digest), None)
        if request is None:
            raise PairingError(410, "配对申请已过期, 请重新申请")
        if request.approved_by is None:
            return None
        del self._requests[request.id]
        approver = request.approved_by
        secret, row = await self.issue(label=request.label, via=f"approve:{approver}", client=client)
        if approver in self._compromised:  # 签发途中批准它的那个会话被判抢用
            await self._compromise(approver)
            raise PairingError(410, "配对申请已作废, 请重新申请")
        return secret, row


# --- 请求判定 ---


def _source_ok(headers: Headers, configured: list[str]) -> bool:
    """带凭据的请求还要来自本页面: 浏览器说是同源, 且 ``Origin`` 和 ``Host`` 对得上 (或在白名单里)."""
    from .middleware import _origin_allowed  # 中间件模块引本模块

    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() != "same-origin":
        return False
    origin = headers.get("origin")
    if origin is None:
        return True
    return _origin_allowed(origin, headers.get("host"), configured)


def verdict(service: UiSessionService, connection: HTTPConnection, configured: list[str]) -> UiVerdict:
    secret = connection.cookies.get(service.cookie_name)
    presented = connection.headers.get(HEADER_TOKEN)
    if not secret:
        return UiVerdict(Status.MISSING)
    status, row = service.lookup(secret)
    if status is not Status.OK or row is None:
        return UiVerdict(status, row.id if row is not None else None)
    if not presented:
        return UiVerdict(Status.MISSING, row.id)
    if not hmac.compare_digest(presented.encode(), header_token(secret).encode()):
        return UiVerdict(Status.INVALID, row.id)
    if not _source_ok(connection.headers, configured):
        return UiVerdict(Status.BAD_SOURCE, row.id)
    return UiVerdict(Status.OK, row.id)


def ui_verdict(connection: HTTPConnection) -> UiVerdict:
    """``UiSessionMiddleware`` 记下的结论; 没经过它 (读请求) 的按没带凭据."""
    return connection.scope.get("state", {}).get(STATE_KEY) or UiVerdict(Status.MISSING)


def request_operator(connection: HTTPConnection) -> str:
    """这次请求是谁 (``operator_context.classify`` 加上界面凭据的结论)."""
    return classify(connection.headers, ui=ui_verdict(connection).status is Status.OK)


def same_origin(connection: HTTPConnection) -> bool:
    """签发类接口用: 浏览器发来的必须是本页面自己发的 (脚本不带这两个头, 放行)."""
    fetch_site = connection.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site.strip().lower() in {"same-origin", "none"}
    origin = connection.headers.get("origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == connection.headers.get("host", "").strip().lower()


class UiSessionMiddleware:
    """纯 ASGI: 给 ``/api`` 写请求算出界面凭据的结论. 须在 ``OperationLogMiddleware`` 之外."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] not in ("GET", "HEAD", "OPTIONS")
            and scope["path"].startswith("/api/")
        ):
            runtime = scope["app"].state.runtime
            service: UiSessionService = runtime.ui_sessions
            connection = HTTPConnection(scope)
            found = verdict(service, connection, runtime.config.cold.trusted_origins)
            scope.setdefault("state", {})[STATE_KEY] = found
            if found.status is Status.OK:
                _, row = service.lookup(connection.cookies[service.cookie_name])
                if row is not None:
                    await service.touch(row)
        await self.app(scope, receive, send)
