"""同步中断与单部失败的分类. 日志与账本只写这里的类别名, 不写站点应答原文."""

from __future__ import annotations

from enum import StrEnum


class StopReason(StrEnum):
    """整个同步停下来的原因 (下次运行从现状重新计算, 接着做)."""

    LOGIN_LOST = "login_lost"
    """列表页是未登录页 / 写接口应答是登录页. JavLibrary 没声明登录 cookie 名, 登录熔断对它不生效 (不去猜 cookie 名),
    所以只靠任务结果里的「登录已失效, 请点登录」提示用户用站点设置里的「登录」按钮重新登录."""
    BUDGET_EXHAUSTED = "budget_exhausted"
    """全站请求预算 (每小时 / 每天, 刮削与同步共用) 用完."""
    ACCOUNT_SUSPENDED = "account_suspended"
    UNREACHABLE = "unreachable"
    """连不上站点 (超时、连不上、5xx): 不是账号或封禁问题, 稍后再试."""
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
    PARAMS_UNVERIFIED = "params_unverified"
    """写接口参数 (``type`` 与状态的对应) 还没实测核对 (``FAVORITE_TYPE_VERIFIED`` 为假): 只读清单、算待办, 不写."""
    WRITE_UNVERIFIED = "write_unverified"
    """本次运行第一部写完后重开详情页, 对应按钮没有按预期变化: 写接口的参数或应答判定有问题, 立即停."""
    DELETE_SPIKE = "delete_spike"
    """一次要撤的「删掉的片」太多 (超过 20 部或账本的 5%): 停下, 等用户确认这一批."""
    DISABLED = "disabled"
    """运行中总开关被关掉, 在两部片之间停下."""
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
