"""各站生日占位写法的统计结果缓存 (fork 自有; 算法见 ``amane.aggregate.birthday_precision``).

只存自动统计出的行 (``origin = auto``); 设置里手工补充的在 ``actor_scraping.birthday_placeholder_manual``, 查表时再合并.
整批替换 (``replace_birthday_placeholders``), ``computed_at`` 供「超过多少天就重算」判断.
"""

from datetime import UTC, datetime

from sqlalchemy import Column, Float, Index, Integer, String
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class BirthdayPlaceholder(SQLModel, table=True):
    __tablename__ = "birthday_placeholders"  # type: ignore[assignment]
    __table_args__ = (Index("ix_birthday_placeholders_site", "site", "kind", "value", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    site: str = Field(sa_column=Column(String, nullable=False))
    kind: str = Field(sa_column=Column(String, nullable=False))
    """``month_day`` (整个月-日是占位) / ``day`` (只有日是占位)."""
    value: str = Field(sa_column=Column(String, nullable=False))
    count: int = Field(sa_column=Column(Integer, nullable=False))
    sample: int = Field(sa_column=Column(Integer, nullable=False))
    expected: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    computed_at: datetime = Field(default_factory=_utcnow)
