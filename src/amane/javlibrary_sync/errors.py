"""同步中断与单部失败的分类. 日志与账本只写这里的类别名, 不写站点应答原文."""

from __future__ import annotations

from enum import StrEnum


class StopReason(StrEnum):
    """整个同步停下来的原因 (下次运行从现状重新计算, 接着做)."""

    LOGIN_LOST = "login_lost"
    """列表页是未登录页 / 写接口应答是登录页: 已触发登录熔断, 请用「登录」按钮重新登录."""
    BUDGET_EXHAUSTED = "budget_exhausted"
    """全站请求预算 (每小时 / 每天, 刮削与同步共用) 用完."""
    ACCOUNT_SUSPENDED = "account_suspended"
    SITE_BLOCKED = "site_blocked"
    """被 Cloudflare / IP / 地区拦住, 或站点限流 (429)."""
    WRITE_REJECTED = "write_rejected"
    """写接口返回 401 / 403: 请求格式或登录态不被接受."""
    SOLVER_UNAVAILABLE = "solver_unavailable"
    """没配过盾服务 (写入只能经 solver) 或浏览器通道不可用."""
    PAGE_UNRECOGNIZED = "page_unrecognized"
    """列表页认不出 (改版或被拦截页)."""
    TOO_MANY_FAILURES = "too_many_failures"
    """连续多部失败, 停下免得继续打扰站点."""
    CANCELLED = "cancelled"


class SyncStopped(Exception):
    def __init__(self, reason: StopReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class ItemFailed(Exception):
    """单部影片失败 (没找到、解析不了、站点返回错误码); ``category`` 是类别名, 记进账本的「最后错误」."""

    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)
