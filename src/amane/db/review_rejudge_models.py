"""冲突审核「重审」的操作日志表 (fork 自有; 业务见 ``amane.reviews.rejudge``).

``review_rejudge_log``: 重审每动一条审核行 (自动处理 / 撤回 / 改写理由) 留一行, 记改动前后的列值, 供日志页撤销.
不对审核行建外键 (审核行可能随影片被删, 日志仍要留着).
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Column, Index
from sqlmodel import JSON, Field, SQLModel

if TYPE_CHECKING:
    from .models import Metadata, NfoFieldReview


class RejudgeSettleHook(Protocol):
    """``settle_nfo_review`` 在写锁内调用的重审钩子: 先核对行版本并读旧值, 写完后给出同事务要记的日志."""

    def begin(self, review: NfoFieldReview, metadata: Metadata) -> bool: ...

    def finish(self, review: NfoFieldReview, metadata: Metadata) -> ReviewRejudgeLog: ...


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ReviewRejudgeLog(SQLModel, table=True):
    __tablename__ = "review_rejudge_log"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_review_rejudge_log_kind_row", "kind", "row_id"),
        Index("ix_review_rejudge_log_task", "task_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    task_id: int | None = None
    """执行这次重审的任务 (任务行清理后仍保留编号)."""
    kind: str
    """重审类别 (``RejudgeKind`` 的值)."""
    row_table: str
    """被改的审核行所在表."""
    row_id: int
    outcome: str
    """``auto`` / ``withdraw`` / ``retag`` (``RejudgeOutcome`` 的值)."""
    reason: str = ""
    before: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """改动前被改的列值 (JSON 形态)."""
    after: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """改动后被改的列值; 撤销时当前行必须仍与它一致."""
    follow_ups: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """这次改动带出的后继 (如合并了的演员 id、排了的任务); 没有为空."""
    created_at: datetime = Field(default_factory=_utcnow)
    undone_at: datetime | None = None
    undo_note: str = ""


class ReviewRejudgePreview(SQLModel, table=True):
    """预估时冻结的范围 (第六批): 预估判过的行 (行 id、行版本、判定结果), 执行只处理这些行, 预估之后新出现的行不在这次重审里.

    保留 24 小时 (``PREVIEW_TTL``), 过期由写入新预估时顺手清掉; 过期或不存在的 ``preview_id`` 执行时返回 409."""

    __tablename__ = "review_rejudge_previews"  # type: ignore[assignment]
    __table_args__ = (Index("ix_review_rejudge_previews_created", "created_at"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: str
    scope: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """预估的范围 (``ids`` / ``metadata_ids``)."""
    rows: list[list[Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """``[行 id, 行版本, 判定结果]`` 列表."""
    created_at: datetime = Field(default_factory=_utcnow)
