"""变性/伪娘类演员标记的判定结果表 (fork 自有; 来源名单在 ``performer-lists.db``, 见 ``amane.performer_flag.store``).

两张表各存一类对象的当前标记, 随影片 / 演员删除级联清掉; 每次重算整行替换, 来源与依据在 ``evidence``.
``level`` / ``categories`` 存枚举取值 (``performer_flag.kinds``), 不用 ``Field(Enum)`` (筛选走 LIKE / 等值, 不要成员名落库).
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, Column, Index, String
from sqlmodel import JSON, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MoviePerformerFlag(SQLModel, table=True):
    __tablename__ = "movie_performer_flags"  # type: ignore[assignment]
    __table_args__ = (Index("ix_movie_performer_flags_level", "level", "prompted"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    level: str = Field(sa_column=Column(String, nullable=False))
    prompted: bool = Field(default=True, sa_column=Column(Boolean, nullable=False))
    categories: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    category_conflict: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    evidence: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    category_bases: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    judged_at: datetime = Field(default_factory=_utcnow)
    code_version: str = Field(default="", sa_column=Column(String, nullable=False, server_default=""))


class ActorPerformerFlag(SQLModel, table=True):
    __tablename__ = "actor_performer_flags"  # type: ignore[assignment]
    __table_args__ = (Index("ix_actor_performer_flags_level", "level", "prompted"),)

    actor_id: int = Field(foreign_key="actors.id", primary_key=True, ondelete="CASCADE")
    level: str = Field(sa_column=Column(String, nullable=False))
    prompted: bool = Field(default=True, sa_column=Column(Boolean, nullable=False))
    categories: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    category_conflict: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    evidence: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    category_bases: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    judged_at: datetime = Field(default_factory=_utcnow)
    code_version: str = Field(default="", sa_column=Column(String, nullable=False, server_default=""))
