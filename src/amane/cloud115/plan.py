"""整理清单 (纯函数): 按本地文件索引算出要删到回收站的垃圾与完全相同的副本, 以及要按番号归档的视频.

- 范围: 只看 ``scope.Scope`` 之内的文件.
- 垃圾: 分类为垃圾的文件 (规则见 ``classify.Classifier``), 且放在影片文件夹里: 同一个文件夹里有认出番号的正片,
  或上级文件夹只放着一部片. 别处的 (软件、游戏的 ``.exe`` / ``.html`` 等) 不算. 范围的起点本身不算影片文件夹.
- 完全相同的副本: 视频与压缩包里 SHA-1 与大小都相同的文件, 每组留一个 (优先留核实过的、已在归档目录里的、名字不带 115 自动编号的、上传最早的), 其余删.
- 归档: 只有核实过的视频 (``Scope.verified``) 按番号归档. 一个番号只有一个视频 (相同副本算一个) 时移到它的归档位置 (``layout.ArchiveLayout``), 文件名为番号; 几个视频各自标了不同分集号
  (CD1 / CD2 ...) 时同样归档并保留分集号; 同一番号有几个不同的视频 (片源) 的不动, 列在「多片源」里等片源取舍.
- 压缩包: 移到同一个影片文件夹, 保留原文件名 (分卷不能单独改名, 名字里常带清晰度). 没核实过的压缩包, 番号在片库与系列补全清单里都查不到时不动.
- 没核实过的视频: 移到「未核实」的文件夹, 保留原文件名; 同番号的几个都移到一起, 不和核实过的比较.
- 已归档的片换了位置 (系列改名、分组改了、新片刮到了系列) 时, 它文件夹里的其它文件 (字幕、弃置包) 跟着视频一起移; 里面还有视频留在原处时不带.

标了「不整理」的文件、用户确认不是影片的文件都不进清单. 清单每次执行前按当时的索引重算, 预览只是参考.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from .classify import Cloud115Category, has_copy_suffix, looks_truncated, match_key, target_name
from .layout import UNKNOWN_FILM

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

    from ..db.repos.cloud115 import FileRow
    from .classify import Classifier, JunkHit
    from .layout import ArchiveLayout, FilmFacts
    from .scope import Scope

_FILM_CATEGORIES = frozenset({Cloud115Category.VIDEO.value, Cloud115Category.ARCHIVE.value})
"""装着影片的文件: 视频与压缩包 (压缩包可能是打包的原片)."""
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
    ORGANIZE_UNVERIFIED = "organize_unverified"
    """没核实过的视频与压缩包移到「未核实」的文件夹, 不改名."""


@dataclass(frozen=True, slots=True)
class DeleteStep:
    kind: Cloud115PlanKind
    file: FileRow
    junk: JunkHit | None = None
    """垃圾: 命中的规则."""
    keeper: FileRow | None = None
    """完全相同的副本: 留下的那一份."""


@dataclass(frozen=True, slots=True)
class MoveStep:
    kind: Cloud115PlanKind
    file: FileRow
    number: str
    folders: tuple[str, ...]
    """归档位置, 从归档文件夹到番号逐级列出."""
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
    """归档位置已有同名的别的文件, 这个不动."""

    file: FileRow
    target_path: str


@dataclass
class Plan:
    deletes: list[DeleteStep] = field(default_factory=list)
    moves: list[MoveStep] = field(default_factory=list)
    multi: list[MultiSource] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    in_place: int = 0
    """已经在归档位置、名字也对的视频与压缩包数."""

    def counts(self) -> dict[str, int]:
        result = Counter(step.kind.value for step in self.deletes)
        result.update(step.kind.value for step in self.moves)
        return {kind.value: result.get(kind.value, 0) for kind in Cloud115PlanKind}

    def selected(self, kinds: Collection[Cloud115PlanKind]) -> tuple[list[DeleteStep], list[MoveStep]]:
        return [s for s in self.deletes if s.kind in kinds], [s for s in self.moves if s.kind in kinds]


def _under_root(row: FileRow, root: str) -> bool:
    return row.path.startswith(f"/{root}/")


def _keeper_rank(row: FileRow, scope: Scope) -> tuple[int, int, int, datetime, str]:
    return (
        0 if scope.verified(row.path, row.manual_number) else 1,
        0 if row.path.startswith(f"{scope.archive}/") else 1,
        1 if has_copy_suffix(row.name) or looks_truncated(row.name) else 0,
        row.uploaded_at or _FAR_FUTURE,
        row.id,
    )


def _content_key(row: FileRow) -> tuple[str, int] | None:
    return (row.sha1, row.size) if row.sha1 and row.size > 0 else None


def _keepers(files: Iterable[FileRow], scope: Scope) -> tuple[dict[str, FileRow], list[tuple[FileRow, FileRow]]]:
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
        ordered = sorted(members, key=lambda r: _keeper_rank(r, scope))
        keeper = ordered[0]
        keepers[keeper.id] = keeper
        copies.extend((copy, keeper) for copy in ordered[1:])
    return keepers, copies


def _parent(path: str) -> str:
    return path.rsplit("/", 1)[0] or "/"


def _in_film_folder(rows: Iterable[FileRow], classifier: Classifier, scope: Scope) -> Callable[[FileRow], bool]:
    """判断一个文件是不是放在影片文件夹里. 正片 = 认出番号、比垃圾的大小上限大的视频."""
    films: dict[str, set[str]] = {}
    for row in rows:
        number = row.effective_number
        if (
            row.category == Cloud115Category.VIDEO.value
            and number is not None
            and row.size > classifier.junk_keyword_max_bytes
        ):
            films.setdefault(_parent(row.path), set()).add(match_key(number))
    for root in scope.roots:
        films.pop(root, None)

    def check(row: FileRow) -> bool:
        folder = _parent(row.path)
        return folder in films or len(films.get(_parent(folder), ())) == 1

    return check


def _companions(plan: Plan, rows: Collection[FileRow], archive_root: str) -> list[MoveStep]:
    """已归档的视频要换文件夹时, 同一文件夹里的其它文件也跟着移, 名字不变."""
    leaving = {
        _parent(step.file.path): step
        for step in plan.moves
        if _under_root(step.file, archive_root)
        and _parent(step.file.path).endswith(f"/{step.number}")
        and _parent(step.file.path) != _parent(step.target_path)
    }
    moving = {step.file.id for step in plan.moves}
    for row in rows:
        if row.category in _FILM_CATEGORIES and row.id not in moving:
            leaving.pop(_parent(row.path), None)
    handled = {step.file.id for step in (*plan.moves, *plan.deletes)}
    return [
        MoveStep(step.kind, row, step.number, step.folders, row.name)
        for row in rows
        if row.id not in handled and not row.hold and (step := leaving.get(_parent(row.path))) is not None
    ]


def _organize_kind(facts: FilmFacts) -> Cloud115PlanKind:
    return Cloud115PlanKind.ORGANIZE_LIBRARY if facts.in_library else Cloud115PlanKind.ORGANIZE_OTHER


def build_plan(
    files: Iterable[FileRow],
    classifier: Classifier,
    *,
    scope: Scope,
    layout: ArchiveLayout,
    films: Mapping[str, FilmFacts],
) -> Plan:
    archive_root = layout.root
    rows = [row for row in files if not row.is_dir and scope.covers(row.path)]
    in_film_folder = _in_film_folder(rows, classifier, scope)
    by_path = {row.path: row for row in rows}
    plan = Plan()

    for row in rows:
        if row.category == Cloud115Category.JUNK.value and not row.hold and in_film_folder(row):
            plan.deletes.append(DeleteStep(Cloud115PlanKind.JUNK, row, junk=classifier.junk_hit(row.name, row.size)))

    _, copies = _keepers((r for r in rows if r.category in _FILM_CATEGORIES), scope)
    copy_ids: set[str] = set()
    for copy, keeper in copies:
        copy_ids.add(copy.id)
        if not copy.hold:
            plan.deletes.append(DeleteStep(Cloud115PlanKind.IDENTICAL, copy, keeper=keeper))

    videos: dict[str, list[FileRow]] = {}
    packed: list[FileRow] = []
    unverified: list[FileRow] = []
    for row in rows:
        number = row.effective_number
        if row.category not in _FILM_CATEGORIES or number is None or row.id in copy_ids:
            continue
        if row.category == Cloud115Category.ARCHIVE.value:
            packed.append(row)
        elif scope.verified(row.path, row.manual_number):
            videos.setdefault(match_key(number), []).append(row)
        else:
            unverified.append(row)

    targets: set[str] = set()

    def place(step: MoveStep) -> None:
        if step.file.path == step.target_path:
            plan.in_place += 1
            return
        occupant = by_path.get(step.target_path)
        if (occupant is not None and occupant.id != step.file.id) or step.target_path in targets:
            plan.blocked.append(Blocked(step.file, step.target_path))
            return
        targets.add(step.target_path)
        plan.moves.append(step)

    for key, members in sorted(videos.items()):
        number = Counter((r.effective_number or "").upper() for r in members).most_common(1)[0][0]
        facts = films.get(key, UNKNOWN_FILM)
        cds = [r.cd for r in members]
        if len(members) > 1 and (None in cds or len(set(cds)) != len(cds)):
            plan.multi.append(MultiSource(number, sorted(members, key=lambda r: r.path), facts.in_library))
            continue
        folders = layout.folders(number, facts)
        for row in members:
            if not row.hold:
                place(MoveStep(_organize_kind(facts), row, number, folders, target_name(number, row.cd, row.name)))
    for row in sorted(packed, key=lambda r: r.path):
        number = (row.effective_number or "").upper()
        facts = films.get(match_key(number))
        if scope.verified(row.path, row.manual_number):
            if not row.hold:
                facts = facts or UNKNOWN_FILM
                place(MoveStep(_organize_kind(facts), row, number, layout.folders(number, facts), row.name))
        elif facts is not None:
            unverified.append(row)
    for row in sorted(unverified, key=lambda r: r.path):
        if not row.hold and row.effective_number is not None:
            number = row.effective_number.upper()
            folders = layout.unverified_folders(number)
            place(MoveStep(Cloud115PlanKind.ORGANIZE_UNVERIFIED, row, number, folders, row.name))
    plan.moves.extend(_companions(plan, rows, archive_root))
    return plan
