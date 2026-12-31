"""任务中断与单项失败的分类. 日志、状态与账本只写这里的类别名, 不写页面文本."""

from __future__ import annotations

from enum import StrEnum


class StopReason(StrEnum):
    """整个任务停下来的原因 (下次运行从现状重新计算, 接着做)."""

    LOGIN_REQUIRED = "login_required"
    """页面要求登录 / 会员接口显示未登录."""
    CHALLENGE_REQUIRED = "challenge_required"
    """Cloudflare 人机验证 60 秒内没过."""
    BROWSER_BUSY = "browser_busy"
    """登录窗口正占用浏览器配置目录, 本次跳过."""
    BROWSER_UNAVAILABLE = "browser_unavailable"
    """浏览器起不来 (没装 camoufox、没有显示环境等)."""
    TOO_MANY_FAILURES = "too_many_failures"
    """连续多个项目失败, 停下免得继续打扰站点."""
    USER_ACTIVE = "user_active"
    """用户在用电脑 (空闲时长不到 ``forum.idle_minutes``), 没启动浏览器, 推迟; 不算失败, 调度在 15 分钟后再试."""
    SCREEN_LOCKED = "screen_locked"
    """屏幕锁定 / 屏保 / 输入桌面不是 Default: 同 ``USER_ACTIVE``, 没启动浏览器, 推迟."""
    DISABLED = "disabled"
    """运行中总开关被关掉."""


class ForumStopped(Exception):
    def __init__(self, reason: StopReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class ItemFailed(Exception):
    """单个番号 / 单个帖子失败; ``category`` 是类别名."""

    def __init__(self, category: str, *, clicked: bool = False) -> None:
        self.category = category
        self.clicked = clicked
        """失败前下载按钮已经点下去了 (站方可能已扣次数)."""
        super().__init__(category)
