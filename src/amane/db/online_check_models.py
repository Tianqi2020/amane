"""缺必需项的影片「联网问过哪些站」的记录 (fork 自有; 业务见 ``amane.handlers.online_check``).

每部片一行, 只有必需项仍缺的片才有. ``checked_at`` 为空 = 还有站没答复过, 缺的项不能算「来源没有」 (``db/completeness.py``).
"""

from datetime import datetime

from sqlalchemy import Column
from sqlmodel import JSON, Field, SQLModel


class OnlineCheck(SQLModel, table=True):
    __tablename__ = "online_checks"  # type: ignore[assignment]

    metadata_id: int = Field(primary_key=True, foreign_key="metadata.id", ondelete="CASCADE")
    items: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """为哪些缺项问的 (``CompletenessItem`` 的值)."""
    sites: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """已对这部片答复过的站 (取到 / 查无此片)."""
    attempts: int = 0
    """自动排过几次联网补查."""
    queued_at: datetime | None = None
    """最近一次联网问的时间; 空 = 还没排上."""
    checked_at: datetime | None = None
    """各站都答复过 (或次数用完) 的时间."""
