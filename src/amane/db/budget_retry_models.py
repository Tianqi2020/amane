"""预算 / 过盾补抓的尝试记录 (fork 自有; 见 ``amane.handlers.budget_retry``).

按「站 + 番号」记补抓排过几次、下次最早什么时候再排, 重启后不丢; 超过上限不再自动补 (人在补抓清单里手动点不受限).
"""

from datetime import UTC, datetime

from sqlalchemy import Column, Index, Integer, String
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class BudgetRetryAttempt(SQLModel, table=True):
    __tablename__ = "budget_retry_attempts"  # type: ignore[assignment]
    __table_args__ = (Index("ix_budget_retry_attempts_key", "site", "number", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    site: str = Field(sa_column=Column(String, nullable=False))
    number: str = Field(sa_column=Column(String, nullable=False))
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    last_at: datetime = Field(default_factory=_utcnow)
    next_at: datetime = Field(default_factory=_utcnow)
