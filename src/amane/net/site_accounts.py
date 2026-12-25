"""(fork) 多账号站的选账号: 一次刮削绑定一个账号, 整次用它的 cookie、出口、限速与请求预算.

登录态、出口 IP 与请求频率在站点那边是绑在一起看的, 所以按刮削绑定, 不按请求轮流. 选法: 现在能用的账号里正在绑定的刮削数最少的, 一样多取最久没被选的;
都不能用时取最快恢复的那个 (请求前的总闸照常给出跳过原因). 只有主账号时什么都不做, 与没有这个功能时完全一样.

中途账号不能用了 (停用 / 预算用完 / 出口被限 / 人机验证没过) 且别的账号能用时, 换一个账号把这次刮削重来一遍, 只换一次. 掉登录不换: 可能是站点页面的问题,
换过去会把好的账号也判成掉登录. 说明见 ``docs/dev/proxy-pool.md``「多账号」.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import structlog

from ..account_keys import split_account_key
from .errors import BROWSER_PAUSED_DETAIL, FailureReason, RequestError, SourceError
from .exit_errors import ExitsUnavailable
from .site_session import ACCOUNT_SUSPENDED_DETAIL, BUDGET_EXHAUSTED_DETAIL, CIRCUIT_OPEN_DETAIL, bound_session

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

    from .proxy_pool import ExitRouter
    from .site_session import SessionStore, SiteSession

logger = structlog.get_logger()

CHALLENGE_REST_S = 600.0
"""人机验证没过的账号歇多久再分到刮削 (别的账号都不能用时照样用它)."""
NO_BROWSER_DETAIL = "browser unavailable for this account"
"""其他账号要转浏览器时的失败说明 (``crawlers/http.py``)."""
_CHALLENGE_REASONS = frozenset({FailureReason.CLOUDFLARE_CHALLENGE, FailureReason.CLOUDFLARE_BLOCKED})
_BLOCK_RANK = {None: 0, BUDGET_EXHAUSTED_DETAIL: 1, CIRCUIT_OPEN_DETAIL: 2, ACCOUNT_SUSPENDED_DETAIL: 3}


class AccountPicker:
    """一个多账号站的账号选择; 计数在 ``SessionStore`` 里, 跨设置重建共用."""

    def __init__(self, site: str, sessions: SessionStore, router: ExitRouter) -> None:
        self.site = site
        self._sessions = sessions
        self._router = router

    def candidates(self) -> list[SiteSession]:
        """可以分到刮削的账号; 出口名不认识的不算."""
        return [s for s in self._sessions.accounts(self.site) if s.site in self._router.account_exits]

    def _rank(self, session: SiteSession) -> tuple[int, float, int, int]:
        use = self._sessions.account_use
        return (
            _BLOCK_RANK.get(session.blocked(self._sessions.wall_clock()), 3),
            max(self._router.account_wait(session.site), use.rest.get(session.site, 0.0) - self._sessions.clock()),
            use.active.get(session.site, 0),
            use.picked.get(session.site, 0),
        )

    def ready(self, session: SiteSession) -> bool:
        blocked, wait = self._rank(session)[:2]
        return blocked == 0 and wait <= 0

    def pick(self, exclude: str | None = None) -> SiteSession | None:
        return min((s for s in self.candidates() if s.site != exclude), key=self._rank, default=None)

    @contextmanager
    def bind(self, session: SiteSession) -> Generator[None]:
        use, key = self._sessions.account_use, session.site
        use.turn += 1
        use.picked[key] = use.turn
        use.active[key] = use.active.get(key, 0) + 1
        token = bound_session.set(key)
        try:
            yield
        finally:
            bound_session.reset(token)
            use.active[key] -= 1

    def replacement(self, session: SiteSession, error: Exception) -> SiteSession | None:
        """这次失败是不是因为账号 ``session`` 不能用了, 而别的账号现在能用: 是就返回它."""
        if _challenge_not_passed(error):  # 主账号要靠浏览器过, 过不了时换别的账号, 并歇一会再分给它
            self._sessions.account_use.rest[session.site] = self._sessions.clock() + CHALLENGE_REST_S
        blocked = session.blocked(self._sessions.wall_clock())
        if blocked == CIRCUIT_OPEN_DETAIL:
            return None
        if blocked is None and not isinstance(error, ExitsUnavailable) and self._rank(session)[1] <= 0:
            return None
        other = self.pick(exclude=session.site)
        return other if other is not None and self.ready(other) else None


def _challenge_not_passed(error: Exception) -> bool:
    return isinstance(error, SourceError) and (
        error.reason in _CHALLENGE_REASONS or error.detail in (BROWSER_PAUSED_DETAIL, NO_BROWSER_DETAIL)
    )


async def run_with_account[T](
    picker: AccountPicker | None, call: Callable[[], Awaitable[T]], *, before_retry: Callable[[], None] | None = None
) -> T:
    """选一个账号执行 ``call`` (见模块说明). ``picker`` 为 ``None`` (不是多账号站) 或外层已经绑定了这个站的账号时直接执行.
    ``before_retry`` 在换账号重来之前调用 (丢掉前一次收集的页面)."""
    if picker is None:
        return await call()
    bound = bound_session.get()
    if bound is not None and split_account_key(bound)[0] == picker.site:
        return await call()
    session = picker.pick()
    if session is None:
        return await call()
    try:
        with picker.bind(session):
            return await call()
    except (SourceError, RequestError) as exc:
        other = picker.replacement(session, exc)
        if other is None:
            raise
        logger.info("site account switched", site=picker.site, account=session.site, to=other.site)
        if before_retry is not None:
            before_retry()
    with picker.bind(other):
        return await call()
