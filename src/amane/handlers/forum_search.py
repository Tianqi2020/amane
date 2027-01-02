"""FORUM_SEARCH (fork): 论坛 (x1080x / x999x) 按番号搜帖、下载第一个附件、抽出可复制的链接清单.

只经 ``POST /api/forum/run`` / ``POST /api/forum/tracking`` (手动) 与定时循环 (``forum.auto``, 按设置 ``forum.cron``, 默认北京时间每天 0:10) 提交; 总开关 ``forum.enabled`` 关着时不请求论坛.
逻辑在 ``amane.forum.executor``; 本任务只做装配、把执行报告翻成任务结果、把登录 / 人机验证状态报给界面. 不碰片库文件, 只写三张论坛表与 ``data_dir`` 下的下载目录.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..forum.browser import ForumBrowser
from ..forum.errors import ForumStopped, ItemFailed, StopReason
from ..forum.executor import ForumExecutor, ForumReport
from ..forum.offscreen import keepalive_config
from .models import ForumBoardQuota, ForumSearchPayload, ForumSearchResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from ..config import ForumConfig, HotSettings
    from ..db.repository import Repository
    from ..forum.gateway import ForumGateway
    from ..forum.hub import ForumHub
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["ForumBoardQuota", "ForumSearchHandler", "ForumSearchPayload", "ForumSearchResult"]

#: 这些中断原因算任务失败 (需要用户处理); 其余 (连续失败除外的「下次接着做」类) 算正常结束.
_FAILING_STOPS = frozenset(
    {
        StopReason.LOGIN_REQUIRED,
        StopReason.CHALLENGE_REQUIRED,
        StopReason.BROWSER_UNAVAILABLE,
        StopReason.TOO_MANY_FAILURES,
    }
)

_POSTPONE_TEXT = {
    StopReason.USER_ACTIVE: "用户在用电脑 (空闲时间不到设置里的分钟数, 或有全屏程序), 本次推迟, 15 分钟后自动再试, 直到下一次定时 (手动搜索也要等你离开电脑才会跑)",
    StopReason.SCREEN_LOCKED: "屏幕已锁定 (或屏保 / 登录界面在前), 本次推迟, 15 分钟后自动再试, 直到下一次定时 (手动搜索也要等你回来并离开电脑才会跑)",
}

_STOP_TEXT = {
    StopReason.LOGIN_REQUIRED: "论坛登录已失效, 请到「设置 › 账号与密钥」点 x999x 论坛的「登录」重新登录",
    StopReason.CHALLENGE_REQUIRED: "论坛的人机验证没有通过, 需要在登录窗口里过一次验证 (「设置 › 账号与密钥」里 x999x 论坛的「登录」)",
    StopReason.BROWSER_UNAVAILABLE: "论坛浏览器起不来 (没装 camoufox 或没有显示环境), 请看日志",
    StopReason.TOO_MANY_FAILURES: "连续多个项目失败, 已停止 (多半是站点或登录有问题)",
}

type GatewayFactory = Callable[[ForumConfig], ForumGateway]


def _result(report: ForumReport, *, skipped: str | None = None) -> ForumSearchResult:
    return ForumSearchResult(
        skipped=skipped,
        stopped=report.stopped.value if report.stopped else None,
        numbers_total=report.numbers_total,
        searched=report.searched,
        candidates=report.candidates,
        downloaded=report.downloaded,
        skipped_quota=report.skipped_quota,
        skipped_paid=report.skipped_paid,
        skipped_no_permission=report.skipped_no_permission,
        links=report.links,
        errors=report.errors,
        failures=dict(report.failures),
        found_numbers=list(report.found_numbers),
        boards=[
            ForumBoardQuota(
                board_id=b.board_id, name=b.name, daily_limit=b.daily_limit, used=b.used, remaining=b.remaining
            )
            for b in report.boards
        ],
        reset_at=report.reset_at,
    )


class ForumSearchHandler(TaskHandler[ForumSearchPayload, ForumSearchResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        hub: ForumHub | None,
        *,
        data_dir: Path,
        reconcile: Callable[[], Awaitable[object]],
        hot_source: HotSource | None = None,
        gateway_factory: GatewayFactory | None = None,
    ) -> None:
        super().__init__(payload_t=ForumSearchPayload, result_t=ForumSearchResult)
        self._repo = repo
        self._hot = hot
        self._hub = hub
        self._data_dir = data_dir
        self._reconcile = reconcile
        """``downloads.service`` 的对账. 由调用方传入: 下载请求的预刮削要用处理器的载荷, 这里导入它会成环."""
        self._hot_source = hot_source
        self._gateway_factory = gateway_factory
        self._report: ForumReport | None = None
        """本次 (或最近一次) 运行的执行报告; 崩溃 / 取消时 ``failure_result`` 据此补任务结果. 任务并发上限 1, 不会串."""

    def _current(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._hot

    def _still_enabled(self) -> bool:
        """每个番号之间重读总开关: 运行中被关掉就停."""
        return self._current().forum.enabled

    def _gateway(self, cfg: ForumConfig, hub: ForumHub) -> ForumGateway:
        if self._gateway_factory is not None:
            return self._gateway_factory(cfg)
        return ForumBrowser(
            hub,
            base_url=cfg.base_url,
            proxy=cfg.proxy,
            window_mode=cfg.window_mode,
            idle_minutes=cfg.idle_minutes,
            search_min_interval_s=cfg.search_min_interval_s,
            search_cooldown_default_s=cfg.search_cooldown_default_s,
            search_cooldown_max_s=cfg.search_cooldown_max_s,
        )

    async def handle(self, payload: ForumSearchPayload) -> TaskResult[ForumSearchResult]:
        self._report = None
        cfg = self._current().forum
        if not cfg.enabled:
            return TaskResult(True, result=ForumSearchResult(skipped="论坛下载未启用"))
        hub = self._hub
        if hub is None:
            return TaskResult(False, error="论坛下载未初始化")
        if payload.keepalive:  # (fork, Q588) 排队之后用户可能回来了: 开浏览器前还要按续登录的离开时长查一次
            return await self._keep_session(self._gateway(keepalive_config(cfg), hub), hub)
        gateway = self._gateway(cfg, hub)
        executor = ForumExecutor(
            self._repo,
            gateway,
            cfg,
            data_dir=self._data_dir,
            is_enabled=self._still_enabled,
            progress=self.report_progress,
            reconcile=self._reconcile,
        )
        self._report = executor.report
        try:
            report = await executor.run(payload.numbers or None)
        finally:
            await gateway.aclose()
        self._report_state(hub, report)
        postponed = report.stopped
        if postponed is not None and postponed in _POSTPONE_TEXT:
            hub.defer_retry(reason=postponed.value)
            return TaskResult(True, result=_result(report, skipped=_POSTPONE_TEXT[postponed]))
        hub.clear_deferral("handler_not_postponed")  # 这次没被推迟: 之前记下的重试作废
        if report.stopped is StopReason.BROWSER_BUSY:
            return TaskResult(True, result=_result(report, skipped="登录窗口正在使用论坛的浏览器, 本次跳过"))
        result = _result(report, skipped=report.skipped)
        stopped = report.stopped
        if stopped is not None and stopped in _FAILING_STOPS:
            return TaskResult(False, result=result, error=_STOP_TEXT[stopped])
        return TaskResult(True, result=result)

    @staticmethod
    async def _keep_session(gateway: ForumGateway, hub: ForumHub) -> TaskResult[ForumSearchResult]:
        """(fork, Q588) 开一次会员页 (次数页) 续登录; 不顺利只记状态, 下次到点再试."""
        try:
            await gateway.fetch_wallet()
        except ForumStopped as exc:
            if exc.reason is StopReason.LOGIN_REQUIRED:
                hub.mark_login_required()
            elif exc.reason is StopReason.CHALLENGE_REQUIRED:
                hub.mark_challenge_required()
            return TaskResult(True, result=ForumSearchResult(skipped="保持登录: 这次没成", stopped=exc.reason.value))
        except ItemFailed as exc:
            return TaskResult(True, result=ForumSearchResult(skipped=f"保持登录: 这次没成 ({exc.category})"))
        finally:
            await gateway.aclose()
        hub.mark_working()
        return TaskResult(True, result=ForumSearchResult(skipped="保持登录: 已访问论坛, 没有搜索"))

    @staticmethod
    def _report_state(hub: ForumHub, report: ForumReport) -> None:
        """把任务的结论报给界面: 登录失效 / 需要验证 -> 状态与系统告警; 顺利用上登录态 -> 清掉告警."""
        if report.stopped is StopReason.LOGIN_REQUIRED:
            hub.mark_login_required()
        elif report.stopped is StopReason.CHALLENGE_REQUIRED:
            hub.mark_challenge_required()
        elif report.boards or report.searched:
            hub.mark_working()

    def failure_result(self, payload: ForumSearchPayload) -> ForumSearchResult | None:
        """崩溃 / 取消时留下已完成的部分 (帖子与链接每次入库都已落库, 这里只补任务结果)."""
        return _result(self._report) if self._report is not None else None
