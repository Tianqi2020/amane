"""进程内的系统告警栏: 需要用户处理、但不属于某个任务的状态 (站点登录失效、缺可选依赖等).

告警按 ``key`` 去重, 状态消失时由来源清除. 界面经 ``GET /api/system/alerts`` 取列表并在每页顶部显示
(同翻译服务提示的做法); 变化时还会广播一条 ``log`` 事件 (``data.type == "system.alerts"``), 界面据此立即刷新.
文案由界面按 ``code`` 与 ``params`` 本地化, 后端只给结构化数据.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import structlog

from ..account_keys import split_account_key  # (fork) 多账号
from ..events import Event, EventType
from ..library import op_intents
from ..net.backends import missing_browser_packages
from ..net.camoufox_program import package_fix, packaged

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import HotSettings
    from ..events import EventBus
    from ..handlers.op_recovery import RecoveryReport

logger = structlog.get_logger()

AlertSeverity = Literal["warning", "error"]

CODE_SITE_LOGIN_LOST = "site_login_lost"
"""站点登录失效 (已熔断): ``params = {"site": 站点名}``."""
CODE_SITE_ACCOUNT_SUSPENDED = "site_account_suspended"
"""站点账号被临时停用 (已熔断, 到期前不请求): ``params = {"site": 站点名, "until": 恢复时间 (unix 秒, 字符串)}``; 界面按本地时区显示."""
CODE_CORNER_WINDOW_REQUIRED = "corner_window_required"
"""(fork) 角落小窗等用户确认开窗 (设置 ``corner_window.confirm``): ``params = {"site": 来源名}``; 横幅按钮调「打开验证窗口」接口."""
CODE_MISSING_DEPENDENCY = "missing_dependency"
"""设置里用到的浏览器后端缺可选依赖: ``params = {"package": 包名, "fix": 修复命令}``."""


CODE_MANUAL_OPS_RECOVERED = "manual_ops_recovered"
"""(fork) 启动时处理了上次中断的手动写盘操作: ``params = {"finished", "reverted", "kept": 条数, "detail": 说明}``."""


CODE_BACKUP_CLEANUP = "database_backup_cleanup"
CODE_BACKUP_DISK = "database_backup_disk"  # (fork)
"""(fork) 数据库备份清理没做成或有提醒: ``params = {"reason": 整轮没做的原因 (可为空), "count": 涉及个数, "detail": 文件名或报错}``."""


CODE_DAILY_BACKUP = "database_backup_daily"
"""(fork) 数据库每日备份失败: ``params = {"detail": 报错}``; 登记与清除的键是 ``daily_backup``, 与备份清理的告警分开."""


CODE_TRASH_CLEAR_STUCK = "library_trash_clear_stuck"
"""(fork) 清空库回收目录卡在网络盘上, 库锁还没交还: ``params = {"library": 库名}``; 删除线程结束时撤掉."""


CODE_LIBRARY_IO_STUCK = "library_io_stuck"
"""(fork, Q425) 片库读写久没有返回, 任务还在等: ``params = {"library": 库名}``; 恢复后撤掉."""


CODE_SURFSHARK_UNAVAILABLE = "surfshark_unavailable"
"""(fork) 启用了 Surfshark 节点但连接不上: ``params = {"reason": 原因}``; 期间请求照走原线路."""


@dataclass(frozen=True, slots=True)
class SystemAlert:
    key: str
    code: str
    severity: AlertSeverity
    params: dict[str, str] = field(default_factory=dict)
    since: float = field(default_factory=time.time)


class AlertBoard:
    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        self._alerts: dict[str, SystemAlert] = {}
        self.on_change = on_change

    def raise_alert(self, key: str, code: str, severity: AlertSeverity, **params: str) -> bool:
        """登记告警; 与已有的完全相同时不动, 返回是否有变化."""
        old = self._alerts.get(key)
        if old is not None and old.code == code and old.params == params and old.severity == severity:
            return False
        self._alerts[key] = SystemAlert(key=key, code=code, severity=severity, params=dict(params))
        self._changed()
        return True

    def clear(self, key: str) -> bool:
        if self._alerts.pop(key, None) is None:
            return False
        self._changed()
        return True

    def items(self) -> list[SystemAlert]:
        return sorted(self._alerts.values(), key=lambda a: (a.severity != "error", a.since, a.key))

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()


def refresh_dependency_alerts(hot: HotSettings, board: AlertBoard) -> list[str]:
    """检查设置里要用的浏览器引擎包是否都装了; 缺的打 warning 日志并登记告警, 补上的清掉. 返回缺失的包名. 不阻止启动."""
    missing = missing_browser_packages(hot)
    if packaged():  # (fork, Q630) 打包版本来就不带 patchright
        missing = [package for package in missing if package != "patchright"]
    fix = package_fix()
    for package in missing:
        if board.raise_alert(
            f"{CODE_MISSING_DEPENDENCY}:{package}",
            CODE_MISSING_DEPENDENCY,
            "warning",
            package=package,
            fix=fix,
        ):
            logger.warning(
                "optional dependency missing for configured browser backend",
                package=package,
                fix=fix,
            )
    for key in [a.key for a in board.items() if a.code == CODE_MISSING_DEPENDENCY]:
        if key.split(":", 1)[1] not in missing:
            board.clear(key)
    return missing


def broadcast_changes(board: AlertBoard, bus: EventBus) -> None:
    """告警变化时向界面广播一条 ``log`` 事件 (``data.type == "system.alerts"``); 没有运行中的事件循环时只更新列表."""
    pending: set[asyncio.Task[None]] = set()

    def announce() -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(bus.broadcast(Event(type=EventType.LOG, data={"type": "system.alerts"})))
        pending.add(task)
        task.add_done_callback(pending.discard)

    board.on_change = announce


def _site_params(key: str) -> dict[str, str]:
    """(fork) 会话键拆成告警参数: 多账号站的其他账号另带账号名."""
    site, account = split_account_key(key)
    return {"site": site, "account": account} if account is not None else {"site": site}


def login_state_listener(board: AlertBoard) -> Callable[[str, bool], None]:
    """``SessionStore.on_login_state`` 的实现: 站点登录失效时登记告警, 解除时清掉."""

    def listen(site: str, lost: bool) -> None:
        key = f"{CODE_SITE_LOGIN_LOST}:{site}"
        if lost:
            board.raise_alert(key, CODE_SITE_LOGIN_LOST, "error", **_site_params(site))
        else:
            board.clear(key)

    return listen


def corner_pending_listener(board: AlertBoard) -> Callable[[str, bool], None]:
    """(fork) ``CornerWindowBackend.on_pending`` 的实现: 来源等用户确认开窗时登记告警, 过了验证 (或不用开窗了) 时清掉."""

    def listen(site: str, pending: bool) -> None:
        key = f"{CODE_CORNER_WINDOW_REQUIRED}:{site}"
        if pending:
            board.raise_alert(key, CODE_CORNER_WINDOW_REQUIRED, "warning", site=site)
        else:
            board.clear(key)

    return listen


def node_problem_listener(board: AlertBoard) -> Callable[[str | None], None]:
    """(fork) ``NodeLine`` 的 ``on_problem``: 节点连接不上时登记告警, 恢复或停用时清掉."""

    def listen(problem: str | None) -> None:
        if problem is None:
            board.clear(CODE_SURFSHARK_UNAVAILABLE)
        else:
            board.raise_alert(CODE_SURFSHARK_UNAVAILABLE, CODE_SURFSHARK_UNAVAILABLE, "warning", reason=problem)

    return listen


def suspension_listener(board: AlertBoard) -> Callable[[str, float | None], None]:
    """``SessionStore.on_suspension`` 的实现: 账号停用时登记告警 (带恢复时间), 恢复时清掉."""

    def listen(site: str, until: float | None) -> None:
        key = f"{CODE_SITE_ACCOUNT_SUSPENDED}:{site}"
        if until is not None:
            board.raise_alert(key, CODE_SITE_ACCOUNT_SUSPENDED, "error", **_site_params(site), until=str(int(until)))
        else:
            board.clear(key)

    return listen


def raise_recovery_alert(board: AlertBoard, report: RecoveryReport, *, offline: int = 0) -> None:
    """(fork) 启动时处理了上次中断的写盘操作 (``handlers/op_recovery.py``): 把结果挂到界面."""
    lines = [*report.reverted, *report.finished, *report.kept]
    if lines:
        board.raise_alert(
            CODE_MANUAL_OPS_RECOVERED,
            CODE_MANUAL_OPS_RECOVERED,
            "warning",
            finished=str(len(report.finished)),
            reverted=str(len(report.reverted)),
            kept=str(len(report.kept)),
            offline=str(offline),
            detail="; ".join(lines[:10]),
            # (fork) 「知道了」「再试一次」带回, 之后记录变了就不做
            seen_kept=",".join(
                sorted(r["token"] for r in op_intents.pending() if r.get("kept") and not r.get("offline"))
            ),
            seen_offline=",".join(sorted(r["token"] for r in op_intents.pending() if r.get("offline"))),
        )
