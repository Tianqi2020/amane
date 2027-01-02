"""(fork) 启动步骤逐个包住: 某一步出错程序照常起来, 自动任务先暂停, 告警栏写明是哪一步、能不能「再试一次」.

没做成的步骤记在进程内, 「再试一次」接口 (``api/routes/startup.py``) 按键重跑, 做成即撤告警.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures

if TYPE_CHECKING:
    from .alerts import AlertBoard

logger = structlog.get_logger()

PAUSED_HINT = "自动任务已暂停; 处理好后到任务页点「恢复」"

_current: StartupSteps | None = None


def current() -> StartupSteps | None:
    return _current


def _alert_key(key: str) -> str:
    return f"{failures.CODE_BACKGROUND_FAILURE}:startup:{key}"


class StartupSteps:
    def __init__(self, alerts: AlertBoard) -> None:
        global _current  # noqa: PLW0603 进程级登记表, 启动步骤散在各模块里登记
        self._alerts = alerts
        self.failed: dict[str, tuple[str, Callable[[], Awaitable[Any]]]] = {}
        _current = self

    async def run[T](self, key: str, title: str, action: Callable[[], Awaitable[T]], default: T) -> T:
        """跑一步; 出错记下、告警、返回 ``default``, 不向外抛."""
        try:
            return await action()
        except Exception as exc:
            logger.error("startup step failed", step=key, exc_info=True)
            self.failed[key] = (title, action)
            self._raise(key, title, exc)
            return default

    def _raise(self, key: str, title: str, error: BaseException) -> None:
        self._alerts.raise_alert(
            _alert_key(key),
            failures.CODE_BACKGROUND_FAILURE,
            "error",
            title=title,
            reason=failures.reason_of(error),
            hint=PAUSED_HINT,
            retry=key,
        )

    async def retry(self, key: str) -> None:
        """再跑一次没做成的那一步; 还是不行照常抛出 (告警换成新的原因)."""
        title, action = self.failed[key]
        try:
            await action()
        except Exception as exc:
            self._raise(key, title, exc)
            raise
        self.failed.pop(key, None)
        self._alerts.clear(_alert_key(key))
