"""(fork) 写请求的总记录: 每个 ``/api/*`` 写请求一行 (含失败的). 不记请求体、查询串与任何凭据."""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


class OperationLog(SQLModel, table=True):
    __tablename__ = "operation_log"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)
    operator: str = Field(index=True)
    """见 ``amane.operator_context``."""
    method: str
    path: str
    route: str | None = None
    """匹配到的路由模板; 进路由之前被拒的请求为空."""
    status: int
    request_id: str | None = None
    duration_ms: float
    client: str | None = None
    """别的设备来的请求记来源地址, 本机为空 (同访问日志)."""
    approval: str | None = None
    """脚本带用户同意原话 (``X-Amane-Approval``) 通过「标记 / 人工判定」类接口时记下原话. ``method="SCRIPT"`` 的行
    (直接写库的脚本, ``db/script_writes.py``) 记命令行原样的原话, 其 ``path`` 是脚本名、参数与结果摘要, ``status`` 102 表示进行中.
    无人模式放行的记放行说明 (``api/unattended.py``)."""
    consent: str | None = None
    """(Q505) 审批是怎么过的: ``ui`` / ``approval`` / ``unattended`` / ``e2e``; 不需要审批的请求为空."""
    ui_session_id: int | None = None
    """(Q501) 带有效界面凭据时的会话编号."""
