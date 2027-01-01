"""``GET /api/connections`` 的响应: 只含状态、原因代码、时间与计数, 不含 cookie / 密钥 / 账号."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .rules import BUDGET_WARN_RATIO, EXPIRING_DAYS, Level

ConnectionGroup = Literal["login", "key", "local"]


class ConnectionCheck(BaseModel):
    at: float
    trigger: str = Field(
        description="page (刮削取到的页面) / scheduled (定时检查) / manual (手动测试) / request (请求结果)"
    )
    state: str = Field(description="logged_in / logged_out / unknown / key_ok / key_invalid")
    detail: str | None = Field(default=None, description="判定所据的标记或失败类别 (固定字符串)")


class ConnectionItem(BaseModel):
    id: str = Field(
        description="``site:<站>`` (其他账号是 ``site:<站>@<账号名>``) / ``forum:x999x`` / ``key:<站>`` / ``service:<名>``"
    )
    group: ConnectionGroup
    name: str = Field(description="站点 / 服务的内部名 (界面据此取显示名)")
    account: str | None = Field(default=None, description="(fork) 多账号站的其他账号名; 主账号为空")
    level: Level
    code: str = Field(description="原因代码 (界面本地化)")
    params: dict[str, str] = Field(default_factory=dict)
    paused: bool = Field(default=False, description="该站 / 功能的刮削现在被暂停")
    until: float | None = Field(default=None, description="暂停 / 限制的到期时间 (unix 秒)")
    enabled: bool
    account_set: bool = Field(default=False, description="账号 / 密钥是否已设置 (绝不返回值)")
    cookie_set: bool = False
    last_verified_at: float | None = Field(default=None, description="最近一次确认可用的时间 (unix 秒)")
    cookie_expires_at: float | None = None
    requests_day: int | None = Field(default=None, description="最近 24 小时已发出的请求数")
    requests_day_limit: int | None = None
    expiring_days: int = Field(default=EXPIRING_DAYS, description="Cookie 剩这么多天内算快到期")
    budget_warn_ratio: float = Field(default=BUDGET_WARN_RATIO, description="今日额度用到这个比例算快用完")
    checks: list[ConnectionCheck] = Field(default_factory=list, description="最近几次检查, 新的在前")
    actions: list[str] = Field(
        default_factory=list,
        description="可用的处理按钮: login / import_cookie / test / open_verify / fill_key / recheck / copy_update / settings",
    )


class ConnectionCounts(BaseModel):
    ok: int = 0
    warn: int = 0
    error: int = 0
    off: int = 0


class ConnectionsResponse(BaseModel):
    generated_at: float
    counts: ConnectionCounts
    items: list[ConnectionItem]
