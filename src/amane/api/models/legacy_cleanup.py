"""清除旧文件预览的读模型: 面板只读, 执行仍经任务提交 (``legacy_cleanup``)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ...organize.legacy_cleanup import LegacyKind, LegacySkipReason


class LegacyCleanupFileResponse(BaseModel):
    path: str
    """相对库根, 一律 `/` 分隔."""
    name: str
    kind: LegacyKind
    size: int


class LegacyCleanupSkipResponse(BaseModel):
    reason: LegacySkipReason
    path: str | None = None
    """相对库根; 整部片的跳过没有路径."""
    name: str | None = None
    detail: str = ""


class LegacyCleanupFilmResponse(BaseModel):
    media_file_id: int
    number: str | None = None
    source_dir: str
    """源目录, 相对库根."""
    files: list[LegacyCleanupFileResponse]
    skips: list[LegacyCleanupSkipResponse]
    total_size: int
    film_skip: LegacySkipReason | None = None
    """整部片不清除的原因 (成品核对没通过等); 非空时 ``files`` 为空."""
    film_skip_detail: str = ""


class LegacyCleanupPreviewResponse(BaseModel):
    preview_id: str
    created_at: datetime
    films: int
    """有旧文件可清除的影片数."""
    files: int
    total_size: int
    by_kind: dict[LegacyKind, int] = Field(default_factory=dict)
    """各类别的文件数."""
    reported_films: int = 0
    """不清除但要报告的影片数 (成品核对没通过、只剩被跳过的文件等)."""
    skipped_files: int = 0
    skip_reasons: dict[LegacySkipReason, int] = Field(default_factory=dict)
    """被跳过的文件 / 影片按原因计数 (影片级原因每部算一条)."""
    already_clean: int = 0
    """核对过、源目录里已没有旧文件的影片数."""


class LegacyCleanupFilmsPage(BaseModel):
    section: Literal["cleanable", "reported"]
    items: list[LegacyCleanupFilmResponse]
    total: int
    offset: int
    limit: int
