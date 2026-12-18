"""用户给影片指定的来源详情页网址 (fork 自有; 业务见 ``amane.aggregate.pinned``, 对应上游 PR #578「按指定网址刮削」).

每个 (影片, 站) 一行: 刮削时这个站不搜索, 直接取这一页. 这是用户的判断 (第二层), 不改第一层快照; 网址、指定时间都留着,
来源追溯与详情页据此标「用户指定」.
"""

from datetime import UTC, datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class PinnedSourceUrl(SQLModel, table=True):
    __tablename__ = "pinned_source_urls"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("metadata_id", "site", name="uq_pinned_source_urls_metadata_site"),)

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    site: str
    """站名 (不含语言后缀)."""
    url: str
    """用户给的详情页网址 (原样保存, 取页时也用它)."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
