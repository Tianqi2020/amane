"""(fork) 撤销记录表: 每次删除或改动一行, 前像后像在数据目录 ``archive/undo/`` 下的文件里 (见 ``amane.undo``)."""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(UTC)


class UndoRecord(SQLModel, table=True):
    __tablename__ = "undo_records"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(index=True)
    title: str
    action: str
    origin: str = "user"
    """``user`` 或 ``task:<任务号>``."""
    entity: str = ""
    entity_id: int | None = Field(default=None, index=True)
    batch: str | None = Field(default=None, index=True)
    """一次批量操作分成的几条记录共用的批次号."""
    file: str = ""
    """相对 ``archive/undo`` 的文件名; 空 = 没有留档."""
    bytes: int = 0
    created_at: datetime = Field(default_factory=_now, index=True)
    restored_at: datetime | None = None
    restored_note: str | None = None
    blocked_reason: str | None = None
    """非空 = 这条不能在程序里恢复, 写明原因."""
