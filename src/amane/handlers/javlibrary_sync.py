"""JAVLIBRARY_SYNC (fork): 读账号三份清单存快照, 读 Emby 播放记录, 执行用户批准的账号写入.

经 ``POST /api/javlibrary-sync/run`` (手动)、定时循环 (``javlibrary_sync.auto``) 提交; 总开关 ``javlibrary_sync.enabled`` 关着时不读也不写账号.
``emby_only`` 只读 Emby (``POST /api/javlibrary-sync/emby-watched``), 不碰 JavLibrary, 不受总开关限制.
逻辑在 ``amane.javlibrary_sync.executor`` / ``emby_watched``; 本任务只做装配、把执行报告翻成任务结果. 不改文件.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from ..crawlers.base import Crawler
from ..enums import SiteName
from ..javlibrary_sync.emby_watched import EmbyReport, refresh_watched
from ..javlibrary_sync.executor import SyncExecutor, SyncReport
from ..javlibrary_sync.gateway import HttpGateway
from ..javlibrary_sync.known import StoredPageReader
from .hot_source import HotSource
from .models import JavlibrarySyncPayload, JavlibrarySyncResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..db.repository import Repository
    from ..sources import RawPageStore, SourcesStore

logger = structlog.get_logger()

__all__ = ["JavlibrarySyncHandler", "JavlibrarySyncPayload", "JavlibrarySyncResult"]

#: 这些中断原因算任务失败 (需要用户处理); 预算用完 / 连续失败等是「停在当前位置、下次接着做」, 算正常结束.
_FAILING_STOPS = frozenset(
    {
        "login_lost",
        "account_suspended",
        "write_rejected",
        "solver_unavailable",
        "page_unrecognized",
        "unreachable",
        "site_blocked",
        "too_many_failures",
        "write_unverified",
    }
)

_STOP_TEXT = {
    "login_lost": "JavLibrary 登录已失效, 请到站点设置里点「登录」重新登录",
    "account_suspended": "JavLibrary 账号被站点临时停用, 恢复前不会再请求",
    "write_rejected": "JavLibrary 写接口拒绝了请求 (401/403), 请核对登录与参数",
    "solver_unavailable": "没有可用的过盾服务 (network.browser.solver_url), 写入 JavLibrary 需要它",
    "page_unrecognized": "JavLibrary 清单页认不出 (被拦截或改版)",
    "unreachable": "连不上 JavLibrary (超时或网络不通), 请检查网络或代理, 稍后重试",
    "site_blocked": "JavLibrary 拒绝或限流了请求 (Cloudflare / 429 / 封禁), 已停止",
    "too_many_failures": "连续多部写入失败, 已停止 (多半是站点或登录有问题)",
    "write_unverified": "写入后重开详情页核对, 按钮没有变化, 已停止: 请核对写接口参数与应答判定",
}


def _emby_fields(emby: EmbyReport | None) -> dict[str, Any]:
    if emby is None:
        return {}
    return {
        "emby_status": emby.status,
        "emby_watched": emby.watched,
        "emby_unrecognized": emby.unrecognized,
        "emby_removed": emby.removed,
        "emby_kept": emby.kept,
    }


def _result(report: SyncReport) -> JavlibrarySyncResult:
    return JavlibrarySyncResult(
        stopped=report.stopped.value if report.stopped else None,
        owned_listed=report.owned_listed,
        watched_listed=report.watched_listed,
        wanted_listed=report.wanted_listed,
        planned_add=report.planned_add,
        planned_remove=report.planned_remove,
        added=report.added,
        removed=report.removed,
        failed=report.failed,
        failures=dict(report.failures),
        wanted_added=report.wanted_added,
        wanted_removed=report.wanted_removed,
        ajax_sources=dict(report.ajax_sources),
        ajax_discarded=report.ajax_discarded,
        **_emby_fields(report.emby),
    )


class JavlibrarySyncHandler(TaskHandler[JavlibrarySyncPayload, JavlibrarySyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        factory: CrawlerFactory,
        *,
        sources_store: SourcesStore | None = None,
        raw_page_store: RawPageStore | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=JavlibrarySyncPayload, result_t=JavlibrarySyncResult)
        self._repo = repo
        self._hot = hot
        self._factory = factory
        self._stored = StoredPageReader(sources_store, raw_page_store)
        self._hot_source = hot_source
        self._report: SyncReport | None = None
        """本次 (或最近一次) 运行的执行报告; 崩溃 / 取消时 ``failure_result`` 据此补任务结果. 任务并发上限 1, 不会串."""

    def _current(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._hot

    def _still_enabled(self) -> bool:
        """每部片之间重读总开关: 运行中被关掉就停."""
        return self._current().javlibrary_sync.enabled

    async def _refresh_watched(self) -> EmbyReport:
        return await refresh_watched(self._repo, self._current().media_server)

    async def handle(self, payload: JavlibrarySyncPayload) -> TaskResult[JavlibrarySyncResult]:
        self._report = None
        if payload.emby_only:
            emby = await self._refresh_watched()
            result = JavlibrarySyncResult(emby_only=True, **_emby_fields(emby))
            if emby.status in {"auth_failed", "unavailable"}:
                return TaskResult(False, result=result, error="读不到 Emby 的播放记录, 请检查媒体服务器设置与网络")
            return TaskResult(True, result=result)
        cfg = self._current().javlibrary_sync
        if not cfg.enabled:
            return TaskResult(True, result=JavlibrarySyncResult(skipped="JavLibrary 同步未启用"))
        crawler = await self._factory.get(str(SiteName.JAVLIBRARY))
        if not isinstance(crawler, Crawler):
            return TaskResult(False, error="JavLibrary 来源不可用")
        executor = SyncExecutor(
            self._repo,
            HttpGateway(crawler.client, crawler.base_url),
            cfg,
            stored=self._stored,
            refresh_watched=self._refresh_watched,
            is_enabled=self._still_enabled,
            progress=self.report_progress,
        )
        self._report = executor.report
        report = await executor.run()
        result = _result(report)
        if report.stopped is not None and report.stopped.value in _FAILING_STOPS:
            return TaskResult(False, result=result, error=_STOP_TEXT[report.stopped.value])
        return TaskResult(True, result=result)

    def failure_result(self, payload: JavlibrarySyncPayload) -> JavlibrarySyncResult | None:
        """崩溃 / 取消时留下已完成的部分 (账本每次写入都已落库, 这里只补任务结果)."""
        return _result(self._report) if self._report is not None else None
