"""登录与连接状态页的判定规则 (纯函数, 不碰网络与设置): 输入是已经收集好的事实, 输出是 level 与原因代码.

颜色 (level) 规则:

- ``ok`` 绿: 最近一次检查已登录 / 密钥有效 / 服务可用.
- ``warn`` 黄: 还能用但要注意 (Cookie 7 天内到期、超过 24 小时没验证、今日额度用了 90% 以上、账号被站点临时限制、
  启用了但没填密钥、匿名登录墙冷却中、游客模式、官方 amane 有新版).
- ``error`` 红: 现在用不了、该站刮削已暂停 (未登录 / Cookie 丢失或过期 / 密钥无效 / 要人机验证 / 登录熔断 / 服务连不上).
- ``off`` 灰: 没有启用 (没被任何来源路由用到、总开关关闭).

原因代码 (``code``) 由界面本地化; ``params`` 只放数字、时间戳与固定类别, 不放账号、cookie、密钥.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..release import is_newer

Level = Literal["ok", "warn", "error", "off"]

DAY = 86400.0
EXPIRING_DAYS = 7
STALE_CHECK_S = DAY
BUDGET_WARN_RATIO = 0.9


@dataclass(frozen=True, slots=True)
class Verdict:
    level: Level
    code: str
    params: dict[str, str] = field(default_factory=dict)
    paused: bool = False
    """该站 / 该功能的刮削现在被暂停 (红色里的登录类原因)."""
    until: float | None = None
    """暂停 / 限制的到期时间 (unix 秒)."""


@dataclass(frozen=True, slots=True)
class LoginFacts:
    now: float
    in_use: bool
    """被某个来源路由 (影片、兜底、演员资料) 用到."""
    has_cookie: bool
    """设置里有登录 cookie (没有过期的)."""
    had_cookie_before: bool
    """以前见过它配了登录 cookie, 或者配了登录账号密码: 此刻没有 cookie 就是丢失而不是没配过."""
    cookie_expires_at: float | None
    """已配的登录 cookie 里最早到期的时间; 全部是会话 cookie / 没有记录为 ``None``."""
    cookie_all_expired: bool
    circuit_open: bool
    circuit_detail: str | None
    suspended_until: float | None
    anon_paused_until: float | None
    last_state: str | None
    """最近一次观察的结论: ``logged_in`` / ``logged_out`` / ``unknown``."""
    last_state_detail: str | None
    last_ok_at: float | None
    budget_day: int | None
    budget_day_limit: int | None
    enabled: bool = True
    """(fork) 其他账号可以停用."""
    extra_account: bool = False
    """(fork) 多账号站的其他账号: 没有登录 cookie 时不会分到刮削, 不是以游客身份访问."""
    exit_missing: bool = False
    """(fork) 其他账号选的出口不在代理池里 (或已停用): 不会分到刮削."""


def _judge_without_cookie(f: LoginFacts) -> Verdict:
    """(fork) 设置里没有可用 cookie 时的结论."""
    if f.cookie_all_expired:
        return Verdict("error", "cookie_expired", paused=True)
    if f.anon_paused_until is not None and f.anon_paused_until > f.now:
        return Verdict("warn", "anon_wall_cooldown", until=f.anon_paused_until)
    if f.had_cookie_before:
        return Verdict("error", "cookie_missing", paused=True)
    return Verdict("warn", "account_unused" if f.extra_account else "guest_mode")


def judge_login_site(f: LoginFacts) -> Verdict:
    if not f.enabled or (not f.in_use and not f.has_cookie):
        return Verdict("off", "disabled")
    if f.exit_missing:
        return Verdict("warn", "account_exit_missing", paused=True)
    if f.suspended_until is not None and f.suspended_until > f.now:
        return Verdict("warn", "account_suspended", until=f.suspended_until)
    if f.circuit_open:
        code = "logged_out" if f.circuit_detail == "logged_out" else "login_required"
        return Verdict("error", code, paused=True)
    if not f.has_cookie:
        return _judge_without_cookie(f)
    if f.cookie_all_expired:
        return Verdict("error", "cookie_expired", paused=True)
    if f.last_state == "logged_out":
        return Verdict("error", "logged_out", paused=True)
    if f.cookie_expires_at is not None and f.cookie_expires_at - f.now <= EXPIRING_DAYS * DAY:
        days = max(0, int((f.cookie_expires_at - f.now) // DAY))
        return Verdict("warn", "cookie_expiring", {"days": str(days)})
    if f.budget_day is not None and f.budget_day_limit and f.budget_day >= f.budget_day_limit * BUDGET_WARN_RATIO:
        return Verdict("warn", "budget_high")
    if f.last_ok_at is None:
        return Verdict("warn", "not_verified")
    if f.now - f.last_ok_at > STALE_CHECK_S:
        if f.last_state == "unknown" and f.last_state_detail:
            return Verdict("warn", "check_inconclusive", {"reason": f.last_state_detail})
        return Verdict("warn", "stale_check")
    return Verdict("ok", "logged_in")


@dataclass(frozen=True, slots=True)
class KeyFacts:
    in_use: bool
    credential_missing: str | None
    """缺的设置项名 (``api_token`` / ``api_user``); 都填了为 ``None``."""
    last_state: str | None
    """最近一次请求的观察: ``key_ok`` / ``key_invalid`` / ``None`` (还没请求过)."""


def judge_key_source(f: KeyFacts) -> Verdict:
    if not f.in_use:
        return Verdict("off", "disabled")
    if f.credential_missing is not None:
        return Verdict("warn", "key_missing", {"missing": f.credential_missing})
    if f.last_state == "key_invalid":
        return Verdict("error", "key_invalid", paused=True)
    if f.last_state == "key_ok":
        return Verdict("ok", "key_valid")
    return Verdict("ok", "key_set")


def judge_forum(*, enabled: bool, status: str, has_credentials: bool, tracking: int) -> Verdict:
    """论坛 (x999x): 登录态来自论坛状态记录 (后台任务与登录窗口写入), 不为判定发请求."""
    if not enabled:
        return Verdict("off", "disabled")
    params = {"tracking": str(tracking)}
    if status == "needs_verify":
        return Verdict("error", "needs_verify", params, paused=True)
    if status == "logged_out":
        return Verdict("error", "logged_out", params, paused=True)
    if status == "logged_in":
        return Verdict("ok", "logged_in", params)
    return Verdict("warn", "not_verified", params)


def judge_llm(
    *,
    llm_enabled: bool,
    running: bool,
    model_listed: bool | None,
    models_dir_set: bool,
    pause: str | None,
) -> Verdict:
    if not llm_enabled:
        return Verdict("off", "disabled")
    if pause == "model_missing" or model_listed is False:
        code = "model_missing" if models_dir_set else "model_missing_no_dir"
        return Verdict("error", code, paused=True)
    if pause == "service_down" or not running:
        return Verdict("error", "service_down", paused=True)
    return Verdict("ok", "ready")


def r18_other_instance(
    *, scheduled: bool, importer_id: str | None, own_id: str | None, imported_ago_s: float | None, within_days: int
) -> bool:
    """(fork) 本实例开着定时导入, 而库里这版是另一个实例 ``within_days`` 天内导入的."""
    return (
        scheduled
        and importer_id is not None
        and importer_id != own_id
        and imported_ago_s is not None
        and imported_ago_s <= within_days * DAY
    )


def judge_r18(
    *,
    enabled: bool,
    reachable: bool,
    imported: bool,
    no_url: bool = False,  # (fork) 以下: 每周更新的提示
    data_age_days: int | None = None,
    stale_days: int = 14,
    other_instance: bool = False,
    available: str | None = None,
    remote_late: str | None = None,
    affected: dict[str, str] | None = None,
    external: dict[str, str] | None = None,  # (fork) 库由外部程序导入: ``state`` 加说明用的参数
) -> Verdict:
    if not enabled:
        return Verdict("off", "disabled")
    if not reachable:
        return Verdict("error", "unreachable", paused=True)
    # (fork) ↓
    outside = dict(external or {})
    state = outside.pop("state", None)
    if state in ("over_limit", "over_limit_changes"):
        return Verdict("error", f"external_{state}", outside)
    # (fork) ↑
    if data_age_days is not None and data_age_days > stale_days:
        return Verdict("error", "data_stale", {"days": str(data_age_days)})
    if other_instance:
        return Verdict("warn", "other_instance")
    if no_url:
        return Verdict("warn", "no_url")
    if available is not None:
        return Verdict("warn", "update_available", {"date": available})
    if remote_late is not None:
        return Verdict("warn", "remote_late", {"date": remote_late})
    if state in ("lost", "lost_changes", "failed"):  # (fork) ↓
        return Verdict("warn", f"external_{state}", outside)
    if state is not None:  # pending / checked / checked_changes
        return Verdict("ok", f"external_{state}", outside)  # (fork) ↑
    if affected is not None:
        return Verdict("ok", "affected_pending", affected)
    if not imported:
        return Verdict("ok", "no_import_record")  # 手工导入的数据包没有记录, 照常可用
    return Verdict("ok", "connected")


def judge_media_server(*, enabled: bool, outcome: str | None) -> Verdict:
    """``outcome``: ``ok`` / ``auth`` (密钥被拒) / ``unreachable`` / ``None`` (没探测过)."""
    if not enabled:
        return Verdict("off", "disabled")
    if outcome == "ok":
        return Verdict("ok", "connected")
    if outcome == "auth":
        return Verdict("error", "auth_failed")
    if outcome == "unreachable":
        return Verdict("error", "unreachable")
    return Verdict("warn", "not_verified")


def judge_upstream(*, current: str, latest: str | None) -> Verdict:
    """官方 amane 有没有比现在所基于的更新的版本; ``latest`` 为空 = 没查到."""
    if latest is None:
        return Verdict("warn", "upstream_unknown", {"current": current})
    params = {"current": current, "latest": latest.removeprefix("v")}
    return (
        Verdict("warn", "upstream_newer", params)
        if is_newer(latest, current)
        else Verdict("ok", "upstream_latest", params)
    )


def count_levels(levels: list[Level]) -> dict[str, int]:
    return {name: levels.count(name) for name in ("ok", "warn", "error", "off")}
