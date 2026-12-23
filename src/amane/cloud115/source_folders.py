"""「来源」页: 按归档前的文件夹逐级列出里面的视频与压缩包认成了什么版本, 供用户给文件夹定来源 (``cloud115.folder_rules``)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from .plan import LocatedFile


@dataclass
class SourceFolder:
    path: str
    name: str
    files: int = 0
    versions: Counter[str] = field(default_factory=Counter)
    """版本文件夹名 → 文件数."""
    undecided: int = 0
    """定不了来源、归档前先放「待审核」的文件数."""
    expandable: bool = False
    """下面还有放着影片的子文件夹."""

    def add(self, file: LocatedFile) -> None:
        self.files += 1
        if file.version is not None:
            self.versions[file.version.folder] += 1
        elif file.undecided:
            self.undecided += 1


def source_folders(
    files: Iterable[LocatedFile], archive: str, roots: Collection[str], parent: str | None
) -> list[SourceFolder]:
    """``parent`` 的下一级文件夹 (直接放在 ``parent`` 里的合成它自己那一行, 排最前); 不传时列指定的文件夹 ``roots``.

    按归档前的位置算, 归档之后仍能改. 直接上传到归档文件夹里的不列.
    """
    found: dict[str, SourceFolder] = {}
    for file in files:
        folder = file.origin.rsplit("/", 1)[0] or "/"
        if folder == archive or folder.startswith(f"{archive}/"):
            continue
        if parent is None:
            path = next((root for root in roots if folder == root or folder.startswith(f"{root}/")), None)
        elif folder == parent:
            path = parent
        elif folder.startswith(f"{parent}/"):
            path = f"{parent}/{folder[len(parent) + 1 :].split('/', 1)[0]}"
        else:
            path = None
        if path is None:
            continue
        row = found.setdefault(path, SourceFolder(path=path, name=path.rsplit("/", 1)[-1]))
        row.add(file)
        row.expandable = row.expandable or (path != parent and folder != path)
    return sorted(found.values(), key=lambda row: (row.path != parent, row.path))
