"""``cloud115_originals`` 里两个 JSON 列的结构."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, TypeAdapter

if TYPE_CHECKING:
    from ...db.cloud115_models import Cloud115Original
    from ...db.repos.cloud115 import FileRow


class SourceFile(BaseModel, frozen=True):
    """115 上的一个旧文件 (一卷)."""

    id: str
    parent_id: str
    name: str
    path: str
    size: int
    sha1: str | None
    pick_code: str | None

    @classmethod
    def of(cls, row: FileRow) -> SourceFile:
        return cls(
            id=row.id,
            parent_id=row.parent_id,
            name=row.name,
            path=row.path,
            size=row.size,
            sha1=row.sha1,
            pick_code=row.pick_code,
        )


class PackedFile(BaseModel, frozen=True):
    """包里的一个文件."""

    name: str
    folder: str = ""
    """所在的文件夹, 新包里照旧."""
    size: int
    sha1: str
    md5: str
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    codec: str | None = None

    @property
    def path(self) -> str:
        """包内路径."""
        return f"{self.folder}/{self.name}" if self.folder else self.name


_SOURCES = TypeAdapter(list[SourceFile])
_CONTENTS = TypeAdapter(list[PackedFile])


def sources_of(row: Cloud115Original) -> list[SourceFile]:
    return _SOURCES.validate_python(row.sources)


def contents_of(row: Cloud115Original) -> list[PackedFile]:
    return _CONTENTS.validate_python(row.contents)
