"""JAVLIBRARY_WANT (fork): 「加入下载」里到期的片在 JavLibrary 账号上标「我想要」 / 撤掉.

由 ``downloads.auto`` 在有到期的写入 / 撤销时入队 (不经通用提交入口); 不受 ``javlibrary_sync.enabled`` 限制 (用户 12-18: 加入下载就要写想要), 但和 JAVLIBRARY_SYNC 互斥 (同账号一次一个写入者).
逻辑在 ``amane.javlibrary_sync.want``; 本任务只做装配、把执行报告翻成任务结果. 只写请求表与本地想要清单, 不碰片库.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..crawlers.base import Crawler
from ..enums import SiteName
from ..javlibrary_sync.gateway import HttpGateway
from ..javlibrary_sync.want import WantExecutor, WantReport
from .models import JavlibraryWantPayload, JavlibraryWantResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..db.repository import Repository
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["JavlibraryWantHandler", "JavlibraryWantPayload", "JavlibraryWantResult"]

_FAILING_STOPS = frozenset(
    {
        "login_lost",
        "account_suspended",
        "write_rejected",
        "solver_unavailable",
        "unreachable",
        "site_blocked",
        "write_unverified",
    }
)

_STOP_TEXT = {
    "login_lost": "JavLibrary 登录已失效, 请到站点设置里点「登录」重新登录; 想要的标记稍后自动重试",
    "account_suspended": "JavLibrary 账号被站点临时停用, 恢复前不会再请求",
    "write_rejected": "JavLibrary 写接口拒绝了请求 (401/403), 请核对登录与参数",
    "solver_unavailable": "没有可用的过盾服务 (network.browser.solver_url), 写入 JavLibrary 需要它",
    "unreachable": "连不上 JavLibrary (超时或网络不通), 请检查网络或代理, 稍后自动重试",
    "site_blocked": "JavLibrary 拒绝或限流了请求 (Cloudflare / 429 / 封禁), 已停止, 稍后自动重试",
    "write_unverified": "写入后重开详情页核对, 想要按钮没有变化, 已停止: 请核对写接口参数与应答判定",
}


def _result(report: WantReport, *, test_mode: bool = False) -> JavlibraryWantResult:
    return JavlibraryWantResult(
        held=report.held,
        stopped=report.stopped.value if report.stopped else None,
        due=report.due,
        added=report.added,
        preexisting=report.preexisting,
        removed=report.removed,
        not_on_site=report.not_on_site,
        failed=report.failed,
        failures=dict(report.failures),
        test_mode=test_mode,
    )


class JavlibraryWantHandler(TaskHandler[JavlibraryWantPayload, JavlibraryWantResult]):
    def __init__(
        self, repo: Repository, hot: HotSettings, factory: CrawlerFactory, *, hot_source: HotSource | None = None
    ) -> None:
        super().__init__(payload_t=JavlibraryWantPayload, result_t=JavlibraryWantResult)
        self._repo = repo
        self._hot = hot
        self._factory = factory
        self._hot_source = hot_source
        self._report: WantReport | None = None
        self._test_mode = False

    def _current(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._hot

    async def handle(self, payload: JavlibraryWantPayload) -> TaskResult[JavlibraryWantResult]:
        self._report = None
        self._test_mode = self._current().test_mode.enabled
        crawler = await self._factory.get(str(SiteName.JAVLIBRARY))
        if not isinstance(crawler, Crawler):
            return TaskResult(False, error="JavLibrary 来源不可用")
        executor = WantExecutor(
            self._repo,
            HttpGateway(crawler.client, crawler.base_url),
            self._current().javlibrary_sync,
            progress=self.report_progress,
        )
        self._report = executor.report
        report = await executor.run()
        if self._test_mode and (report.added or report.removed or report.preexisting):
            # 写外部账号不进测试模式记账: 结果里标出来, 日志也留一条, 事后能看出哪些写入发生在测试模式期间
            logger.warning(
                "javlibrary want ran in test mode: external account writes are not journaled",
                added=report.added,
                removed=report.removed,
            )
        result = _result(report, test_mode=self._test_mode)
        if report.stopped is not None and report.stopped.value in _FAILING_STOPS:
            return TaskResult(False, result=result, error=_STOP_TEXT[report.stopped.value])
        return TaskResult(True, result=result)

    def failure_result(self, payload: JavlibraryWantPayload) -> JavlibraryWantResult | None:
        return _result(self._report, test_mode=self._test_mode) if self._report is not None else None
