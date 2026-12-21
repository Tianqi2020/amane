"""整理清单 (纯函数): 按本地文件索引算出要删到回收站的垃圾与完全相同的副本, 以及要按番号归档的视频.

- 垃圾: 分类为垃圾的文件 (规则见 ``classify.Classifier``).
- 完全相同的副本: 视频与压缩包里 SHA-1 与大小都相同的文件, 每组留一个 (优先留已在归档目录里的、名字不带 115 自动编号的、上传最早的), 其余删.
- 归档: 一个番号只有一个视频 (相同副本算一个) 时移到 ``/<归档根>/<前缀>/<番号>/<番号>.<扩展名>``; 几个视频各自标了不同分集号
  (CD1 / CD2 ...) 时同样归档并保留分集号; 同一番号有几个不同的视频 (片源) 的不动, 列在「多片源」里等片源取舍.

标了「不整理」的文件、用户确认不是影片的文件都不进清单. 清单每次执行前按当时的索引重算, 预览只是参考.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from ..db.repos.cloud115 import child_path
from .classify import Cloud115Category, has_copy_suffix, looks_truncated, match_key, target_folders, target_name

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from ..db.repos.cloud115 import FileRow
    from .classify import Classifier

_DEDUP_CATEGORIES = frozenset({Cloud115Category.VIDEO.value, Cloud115Category.ARCHIVE.value})
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)


class Cloud115PlanKind(StrEnum):
    JUNK = "junk"
    """删除垃圾文件."""
    IDENTICAL = "identical"
    """删除完全相同的副本."""
    ORGANIZE_LIBRARY = "organize_library"
    """归档片库里有的番号."""
    ORGANIZE_OTHER = "organize_other"
    """归档片库里没有的番号."""


@dataclass(frozen=True, slots=True)
class DeleteStep:
    kind: Cloud115PlanKind
    file: FileRow
    why: str
    keeper: FileRow | None = None
    """完全相同的副本: 留下的那一份."""


@dataclass(frozen=True, slots=True)
class MoveStep:
    kind: Cloud115PlanKind
    file: FileRow
    number: str
    folders: tuple[str, str, str]
    """``(归档根, 番号前缀, 番号)``."""
    name: str
    """归档后的文件名."""

    @property
    def target_path(self) -> str:
        return "/" + "/".join((*self.folders, self.name))


@dataclass(frozen=True, slots=True)
class MultiSource:
    """同一番号有几个不同的视频, 这一版不动."""

    number: str
    files: list[FileRow]
    in_library: bool


@dataclass(frozen=True, slots=True)
class Blocked:
    file: FileRow
    why: str


@dataclass
class Plan:
    deletes: list[DeleteStep] = field(default_factory=list)
    moves: list[MoveStep] = field(default_factory=list)
    multi: list[MultiSource] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    in_place: int = 0
    """已经在归档位置、名字也对的视频数."""

    def counts(self) -> dict[str, int]:
        result = Counter(step.kind.value for step in self.deletes)
        result.update(step.kind.value for step in self.moves)
        return {kind.value: result.get(kind.value, 0) for kind in Cloud115PlanKind}

    def selected(self, kinds: Collection[Cloud115PlanKind]) -> tuple[list[DeleteStep], list[MoveStep]]:
        return [s for s in self.deletes if s.kind in kinds], [s for s in self.moves if s.kind in kinds]


def _under_root(row: FileRow, root: str) -> bool:
    return row.path.startswith(f"/{root}/")


def _keeper_rank(row: FileRow, root: str) -> tuple[int, int, datetime, str]:
    return (
        0 if _under_root(row, root) else 1,
        1 if has_copy_suffix(row.name) or looks_truncated(row.name) else 0,
        row.uploaded_at or _FAR_FUTURE,
        row.id,
    )


def _content_key(row: FileRow) -> tuple[str, int] | None:
    return (row.sha1, row.size) if row.sha1 and row.size > 0 else None


def _keepers(files: Iterable[FileRow], root: str) -> tuple[dict[str, FileRow], list[tuple[FileRow, FileRow]]]:
    """每份内容留下的那个文件 (按文件 id 索引), 以及 ``(副本, 留下的)``."""
    groups: dict[tuple[str, int], list[FileRow]] = {}
    keepers: dict[str, FileRow] = {}
    for row in files:
        key = _content_key(row)
        if key is None:
            keepers[row.id] = row
        else:
            groups.setdefault(key, []).append(row)
    copies: list[tuple[FileRow, FileRow]] = []
    for members in groups.values():
        ordered = sorted(members, key=lambda r: _keeper_rank(r, root))
        keeper = ordered[0]
        keepers[keeper.id] = keeper
        copies.extend((copy, keeper) for copy in ordered[1:])
    return keepers, copies


def build_plan(
    files: Iterable[FileRow], classifier: Classifier, *, archive_root: str, library_keys: Collection[str]
) -> Plan:
    rows = [row for row in files if not row.is_dir and not row.excluded]
    by_path = {row.path: row for row in rows}
    plan = Plan()

    for row in rows:
        if row.category == Cloud115Category.JUNK.value and not row.hold:
            plan.deletes.append(
                DeleteStep(Cloud115PlanKind.JUNK, row, classifier.junk_reason(row.name, row.size) or "垃圾规则")
            )

    _, copies = _keepers((r for r in rows if r.category in _DEDUP_CATEGORIES), archive_root)
    copy_ids: set[str] = set()
    for copy, keeper in copies:
        copy_ids.add(copy.id)
        if not copy.hold:
            plan.deletes.append(
                DeleteStep(Cloud115PlanKind.IDENTICAL, copy, f"与 {keeper.path} 完全相同", keeper=keeper)
            )

    videos: dict[str, list[FileRow]] = {}
    for row in rows:
        number = row.effective_number
        if row.category != Cloud115Category.VIDEO.value or number is None or row.id in copy_ids:
            continue
        videos.setdefault(match_key(number), []).append(row)

    for key, members in sorted(videos.items()):
        number = Counter((r.effective_number or "").upper() for r in members).most_common(1)[0][0]
        in_library = key in library_keys
        kind = Cloud115PlanKind.ORGANIZE_LIBRARY if in_library else Cloud115PlanKind.ORGANIZE_OTHER
        cds = [r.cd for r in members]
        if len(members) > 1 and (None in cds or len(set(cds)) != len(cds)):
            plan.multi.append(MultiSource(number, sorted(members, key=lambda r: r.path), in_library))
            continue
        folders = target_folders(archive_root, number)
        for row in members:
            if row.hold:
                continue
            step = MoveStep(kind, row, number, folders, target_name(number, row.cd, row.name))
            if row.path == step.target_path:
                plan.in_place += 1
                continue
            occupant = by_path.get(step.target_path)
            if occupant is not None and occupant.id != row.id:
                plan.blocked.append(Blocked(row, f"归档位置已有同名文件 {step.target_path}"))
                continue
            plan.moves.append(step)
    return plan


def folder_path(folders: tuple[str, ...]) -> str:
    path = "/"
    for name in folders:
        path = child_path(path, name)
    return path
