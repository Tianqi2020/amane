"""兜底站请求失败的记录 (fork 自有; 业务见 ``amane.aggregate.rescue_failures`` 与 ``amane.handlers.rescue_retry``, 台账 Q214).

第三段 (兜底来源 / 按需站) 的站点失败 (质询 / 403 / 超时 / 429 / 网络错等, ``not_found`` 这类确定结论除外) 以前只写在任务结果里: 兜底站不在路由里,
库里没有它的快照可打 ``_stale``, 来源追溯的站点缺口 (``lineage/site_gaps.py``) 查不到, 一键补抓 (``only_sites``) 也补不到.
这里每个 (影片, 站) 一行, 后来这个站对这部片有了答复 (取到 / 查无此片) 就记 ``resolved_at``.

``rescue_site_health``: 每个站连续失败几次、是否被判故障; 故障后第一次成功是「恢复」, 触发按站自动补抓.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Column, Index, UniqueConstraint
from sqlmodel import JSON, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class RescueFailure(SQLModel, table=True):
    __tablename__ = "rescue_failures"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("metadata_id", "site", name="uq_rescue_failures_metadata_site"),
        Index("ix_rescue_failures_site_resolved", "site", "resolved_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    site: str
    """站名 (不含语言后缀)."""
    status: str
    """``failed`` (请求出错) / ``timeout`` (取回超时 / 排队超限), 取自 ``RescueSiteReport.status``."""
    reason: str | None = None
    """失败原因 (``FailureReason`` 的值, 或 ``cooldown`` / ``fetch_timeout`` / ``queue_timeout``); 取不到时为空."""
    http_status: int | None = None
    wanted: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """失败时这个站打算补的字段 (影片当时为空、该站又允许补的); 自动补抓只在其中仍有空的字段时才排. 另有记号值, 没答复前一直算还缺: ``incomplete`` (存档兜底没做完)、
    ``named`` (任务点名问的, 补抓时照样点名)."""
    costar_only: bool = False
    """只因共演缺口请求的 (没有空字段要补): 自动补抓只在影片还有待审共演时才排."""
    task_id: int | None = None
    """最近一次失败的刮削任务."""
    first_failed_at: datetime = Field(default_factory=_utcnow)
    last_failed_at: datetime = Field(default_factory=_utcnow)
    retries: int = 0
    """自动补抓已排过几次 (每片每站有上限, 见 ``scraping.rescue_retry_max``)."""
    last_retry_at: datetime | None = None
    resolved_at: datetime | None = None
    resolved_by: str = ""
    """``answered`` (之后取到了结果) / ``not_found`` (站里查无此片) / ``backfill_superseded`` ... 空 = 未解决."""
    source: str = "scrape"
    """``scrape`` (刮削时记的) / ``backfill`` (迁移时从历史任务结果回填的) / ``revived`` (站点恢复时从固定失败复活的)."""


class RescueSiteHealth(SQLModel, table=True):
    __tablename__ = "rescue_site_health"  # type: ignore[assignment]

    site: str = Field(primary_key=True)
    consecutive_failures: int = 0
    """自上次成功起连续失败的影片请求数."""
    last_failure_at: datetime | None = None
    last_success_at: datetime | None = None
    faulty_since: datetime | None = None
    """连续失败达到阈值 (``scraping.rescue_fault_threshold``) 的时间; 空 = 当前没有判故障."""
    last_recovered_at: datetime | None = None
    recovery_note: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """最近一次恢复时自动补抓排了几部 / 跳过几部及原因."""
