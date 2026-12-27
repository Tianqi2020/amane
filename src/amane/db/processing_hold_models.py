"""(fork) 「暂停处理」标记的两张表."""

from datetime import UTC, datetime

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel


class ProcessingHold(SQLModel, table=True):
    """一次暂停一行; 按番号的归一键认, 不分版本, 不挂 metadata_id (影片行删掉、重新入库后仍然有效). 解除不删行."""

    __tablename__ = "processing_holds"  # type: ignore[assignment]
    __table_args__ = (
        Index("ux_processing_holds_active_key", "key", unique=True, sqlite_where=text("released_at IS NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    number: str = Field(nullable=False)
    key: str = Field(nullable=False)
    reason: str = Field(nullable=False)
    note: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    released_at: datetime | None = None
    release_basis: str | None = None
    operator: str | None = None
    """(fork) 经接口加标记的操作者; 启动导入清单等程序写的为空."""
    release_operator: str | None = None
    """(fork) 经接口解除标记的操作者."""


class ProcessingHoldState(SQLModel, table=True):
    """单行: 清单是否初始化过, 以及上次启动导入清单文件的错误."""

    __tablename__ = "processing_hold_state"  # type: ignore[assignment]

    id: int = Field(default=1, primary_key=True)
    initialized_at: datetime | None = None
    import_error: str | None = None
