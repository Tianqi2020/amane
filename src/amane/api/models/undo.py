"""(fork) 修改记录接口的模型."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class UndoRecordItem(BaseModel):
    id: int
    kind: str
    title: str
    action: str
    origin: str
    entity: str
    entity_id: int | None
    batch: str | None
    bytes: int
    created_at: datetime
    restored_at: datetime | None
    restored_note: str | None
    blocked_reason: str | None


class UndoRecordList(BaseModel):
    items: list[UndoRecordItem]
    total: int
    total_bytes: int


class UndoColumnChange(BaseModel):
    column: str
    before: str | None
    after: str | None
    secret: bool = False
    """密钥类: 只写「已改」, 前后值都不给."""


class UndoRowChange(BaseModel):
    table: str
    op: Literal["delete", "update", "insert"]
    id: str
    label: str
    columns: list[UndoColumnChange]


class UndoRecordDetail(UndoRecordItem):
    changes: list[UndoRowChange]
    truncated: bool = False
    archive_missing: bool = False


class UndoMissing(BaseModel):
    table: str
    id: str
    reason: str


class UndoSkipped(BaseModel):
    table: str
    id: str
    column: str
    reason: str


class UndoRestoreResponse(BaseModel):
    already: bool
    restored: int
    missing: list[UndoMissing]
    skipped: list[UndoSkipped]
    notes: list[str]
    record_id: int | None
