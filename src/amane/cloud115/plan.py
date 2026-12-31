"""整理清单 (纯函数): 按本地文件索引算出要删到回收站的垃圾与完全相同的副本, 以及要按番号归档的视频与压缩包.

- 范围: 只看 ``scope.Scope`` 之内的文件.
- 垃圾: 分类为垃圾的文件 (规则见 ``classify.Classifier``), 且放在影片文件夹里: 同一个文件夹里有认出番号的正片,
  或上级文件夹只放着一部片. 别处的 (软件、游戏的 ``.exe`` / ``.html`` 等) 不算. 范围的起点本身不算影片文件夹.
- 完全相同的副本: 视频与压缩包里 SHA-1 与大小都相同的文件, 每组留一个 (优先留核实过的、认得出来源的, 见 ``_keeper_rank``), 其余删.
- 归档: 核实过的 (``Scope.verified``) 移到 ``<番号文件夹>/<版本文件夹>`` (``layout.ArchiveLayout`` 与 ``versions.Versions``). 同一番号的几个来源、几个清晰度都留.
  没核实过的移到「未核实」, 其中压缩包的番号在片库与系列补全清单里都查不到时不动.
- 待审核: 核实过、但定不了来源的, 与登记表里标明要审核的来源, 先移到归档文件夹里的「待审核」 (``scope.REVIEW``), 里面与原来的
  文件夹结构、文件名一模一样. 用户在 115 上看过以后, 再执行「审核通过」移到归档位置: 定不了来源的归在「未核实」里, 番号文件夹下留着原来那一级
  文件夹的名字. 在「待审核」里的不删, 也不拿来和别的文件比对副本.
- 文件名不改 (分卷不能单独改名, 名字里常带清晰度、分段与修正标记); 只有名字里认不出番号的在前面补上番号, 离开原文件夹后才认得出 (定不了来源的与放「待审核」的不补).
- 跟着走的文件: 与影片同一文件夹、番号相同的字幕、图片、说明等, 影片全部去同一处时一起移. 弃置时打的 data / internal 包跟着番号文件夹走, 不当成原档.
  单独存放的字幕移到番号文件夹的「字幕」里; 几份同名时, 内容相同的留一份, 不同的都留, 后面的加序号.
- 补版本号: 归档里转码版文件夹中还没带版本号的我们的包, 原地改名补 v00 (``versions.unnumbered_pack``). 这次要移动或删除的不列.
- 复制归档 (``copying``): 归档文件夹以外的东西只读. 要归档的复制过去 (``MoveStep.copy``); 内容已经在归档里或装进了新包的不再列, 只计数;
  归档外的垃圾与副本只列出来标「不复制」(``DeleteStep.kept``). 本软件以前移进归档、归档外没有同内容的 (``only_in_archive``),
  列「复制回原文件夹」; 在复制回去之前它们不删、不列「审核通过」、不重新打包.

标了「不整理」的文件、用户确认不是影片的文件都不进清单. 清单每次执行前按当时的索引重算, 只做提交时看过的项 (``step_key``).
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from itertools import count
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple

from .classify import Cloud115Category, archived_name, has_copy_suffix, is_side_pack, looks_truncated, match_key
from .layout import UNKNOWN_FILM
from .scope import REVIEW
from .versions import SUBTITLE, UNKNOWN_LEVEL, unnumbered_pack

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from ..db.cloud115_models import Cloud115OpReason
    from ..db.repos.cloud115 import FileMark, FileRow
    from .classify import Classifier, JunkHit
    from .layout import ArchiveLayout, FilmFacts
    from .scope import Scope
    from .versions import Version, Versions

FILM_CATEGORIES = frozenset({Cloud115Category.VIDEO.value, Cloud115Category.ARCHIVE.value})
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
    """没核实过的视频与压缩包移到「未核实」的文件夹."""
    REVIEW = "review"
    """定不了来源的、要审核的来源的, 先移到「待审核」."""
    APPROVED = "approved"
    """用户看过以后, 从「待审核」移到归档位置."""
    NUMBER_PACKS = "number_packs"
    """给归档里没带版本号的转码包补上 v00, 只改名."""
    RESTORE_ORIGINALS = "restore_originals"
    """以前移进归档的原文件复制回原文件夹, 归档里那份留着."""


@dataclass(frozen=True, slots=True)
class DeleteStep:
    kind: Cloud115PlanKind | Cloud115OpReason
    file: FileRow
    junk: JunkHit | None = None
    """垃圾: 命中的规则."""
    keeper: FileRow | None = None
    """完全相同的副本: 留下的那一份."""
    in_pack: bool = False
    """留下的是装着这个文件的新包."""
    kept: bool = False
    """复制归档方式下归档外的文件: 不删, 只是不复制它. 不能执行."""


@dataclass(frozen=True, slots=True)
class MoveStep:
    kind: Cloud115PlanKind | Cloud115OpReason
    file: FileRow
    number: str
    folders: tuple[str, ...]
    """归档位置, 从归档文件夹到番号逐级列出."""
    name: str
    """归档后的文件名."""
    copy: bool = False
    """复制过去, 原件不动."""

    @property
    def target_path(self) -> str:
        return "/" + "/".join((*self.folders, self.name))


def step_key(step: DeleteStep | MoveStep) -> str:
    """清单里这一项的指纹: 用户在预览里看到的是不是它 (提交时记下, 执行时只做记下的).

    移动与复制不含文件现在的名字 (改了名、还没移走就被打断, 续跑时仍要认得出), 含所在文件夹: 看过以后挪过地方的不做.
    """
    row = step.file
    if isinstance(step, DeleteStep):
        keeper = step.keeper.id if step.keeper is not None else None
        parts = [step.kind.value, row.id, row.path, row.size, row.sha1, keeper, step.in_pack]
    else:
        parts = [step.kind.value, row.id, row.parent_id, row.size, row.sha1, step.target_path, step.copy]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:24]


def unseen_steps[T: (DeleteStep, MoveStep)](steps: Iterable[T], seen: Collection[str]) -> tuple[list[T], list[T]]:
    """(提交时看到过的, 之后才多出来的)."""
    wanted: list[T] = []
    extra: list[T] = []
    for step in steps:
        (wanted if step_key(step) in seen else extra).append(step)
    return wanted, extra


@dataclass(frozen=True, slots=True)
class Blocked:
    """归档位置已有同名的别的文件, 这个不动."""

    file: FileRow
    target_path: str


@dataclass
class Plan:
    deletes: list[DeleteStep] = field(default_factory=list)
    moves: list[MoveStep] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    in_place: int = 0
    """已经在归档位置的视频与压缩包数."""
    copied: int = 0
    """归档外、内容已经在归档里的文件数 (复制归档方式)."""
    unreturned: int = 0
    """原件现在只在归档里、要先复制回原文件夹的文件数."""
    restore_held: int = 0
    """其中因为标了不整理而不列复制回去的."""

    def counts(self) -> dict[str, int]:
        result = Counter(step.kind.value for step in self.deletes if not step.kept)
        result.update(step.kind.value for step in self.moves)
        return {kind.value: result.get(kind.value, 0) for kind in Cloud115PlanKind}

    def selected(self, kinds: Collection[Cloud115PlanKind]) -> tuple[list[DeleteStep], list[MoveStep]]:
        deletes = [s for s in self.deletes if s.kind in kinds and not s.kept]
        return deletes, [s for s in self.moves if s.kind in kinds]

    def seen(self, kinds: Collection[Cloud115PlanKind]) -> list[str]:
        """这几类每一项的指纹 (排好序)."""
        deletes, moves = self.selected(kinds)
        return sorted(step_key(step) for step in [*deletes, *moves])

    def digests(self) -> dict[str, str]:
        """每一类现在内容的摘要: 提交执行时带回来, 对不上说明看过以后清单变了."""
        keys: dict[str, list[str]] = {}
        for step in [*(s for s in self.deletes if not s.kept), *self.moves]:
            keys.setdefault(step.kind.value, []).append(step_key(step))
        return {kind: seen_digest(found) for kind, found in keys.items()}


def seen_digest(keys: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class LocatedFile:
    """一个文件与它归档前的位置."""

    row: FileRow
    origin: str
    version: Version | None
    verified: bool
    reviewing: bool = False
    """在「待审核」里."""

    @property
    def undecided(self) -> bool:
        """要归档, 但定不了来源."""
        row = self.row
        return self.verified and self.version is None and not row.hold and row.effective_number is not None

    def needs_review(self, scope: Scope) -> bool:
        """归档之前要先放「待审核」. 已经在归档里的不再审."""
        if not self.verified or scope.archived(self.row.path):
            return False
        return self.version is None or self.version.review


def locate(row: FileRow, mark: FileMark | None, scope: Scope, versions: Versions) -> LocatedFile:
    # 移出归档文件夹的以现在的位置为准, 归档过一次的记录不再算数.
    origin = mark.origin if mark is not None and mark.origin is not None and scope.archived(row.path) else row.path
    return LocatedFile(
        row=row,
        origin=origin,
        version=versions.resolve(origin, mark.version if mark is not None else None),
        verified=scope.verified(row.path, row.manual_number, origin),
        reviewing=scope.reviewing(row.path),
    )


def _keeper_rank(file: LocatedFile, scope: Scope) -> tuple[int, int, int, int, int, datetime, str]:
    row = file.row
    return (
        0 if file.verified else 1,
        file.version.level if file.version is not None else UNKNOWN_LEVEL,
        file.version.rank if file.version is not None else sys.maxsize,
        0 if scope.archived(row.path) else 1,
        1 if has_copy_suffix(row.name) or looks_truncated(row.name) else 0,
        row.uploaded_at or _FAR_FUTURE,
        row.id,
    )


def _content_key(row: FileRow) -> tuple[str, int] | None:
    return (row.sha1, row.size) if row.sha1 and row.size > 0 else None


def _copies(files: Iterable[LocatedFile], scope: Scope) -> list[tuple[FileRow, FileRow]]:
    """内容完全相同的几份里, 每个多余的与留下的那个."""
    groups: dict[tuple[str, int], list[LocatedFile]] = {}
    for file in files:
        key = _content_key(file.row)
        if key is not None:
            groups.setdefault(key, []).append(file)
    copies: list[tuple[FileRow, FileRow]] = []
    for members in groups.values():
        keeper, *rest = sorted(members, key=lambda f: _keeper_rank(f, scope))
        copies.extend((copy.row, keeper.row) for copy in rest)
    return copies


def _numbered(name: str, order: int) -> str:
    stem, dot, suffix = name.rpartition(".")
    return f"{stem}-{order}{dot}{suffix}" if stem else f"{name}-{order}"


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


def _organize_kind(facts: FilmFacts) -> Cloud115PlanKind:
    return Cloud115PlanKind.ORGANIZE_LIBRARY if facts.in_library else Cloud115PlanKind.ORGANIZE_OTHER


@dataclass(frozen=True, slots=True)
class _Target:
    kind: Cloud115PlanKind
    number: str
    folders: tuple[str, ...]


def _kept_folder(file: LocatedFile, key: str, scope: Scope) -> tuple[str, ...]:
    """定不了来源的片留着原来最里一级文件夹的名字: 它常写着是哪一版, 也免得几版的同名文件撞在一起. 那一级是番号文件夹或范围的起点时没有."""
    parent = _parent(file.origin)
    name = parent.rsplit("/", 1)[-1]
    if not file.undecided or not name or parent in scope.roots or key in match_key(name):
        return ()
    return (name,)


class _Followers:
    """同一文件夹里同一部片的其它文件跟着去哪: ``None`` = 影片有留在原处的, 或去了几个地方."""

    def __init__(self, archive: str) -> None:
        self._archive = archive
        self._beside: dict[tuple[str, str], set[_Target | None]] = {}
        """(视频或压缩包所在的文件夹, 番号比对键) → 它们去的文件夹."""
        self._film: dict[tuple[str, str], set[_Target | None]] = {}
        """(归档里的番号文件夹, 番号比对键) → 新的番号文件夹."""

    def film(self, row: FileRow, key: str, target: _Target | None, film_folder: tuple[str, ...] | None) -> None:
        parent = _parent(row.path)
        self._beside.setdefault((parent, key), set()).add(target)
        moved = _Target(target.kind, target.number, film_folder) if target is not None and film_folder else None
        if parent.startswith(f"{self._archive}/"):
            for folder in (parent, _parent(parent)):
                if match_key(folder.rsplit("/", 1)[-1]) == key:
                    self._film.setdefault((folder, key), set()).add(moved)

    def of(self, row: FileRow, key: str) -> tuple[bool, _Target | None]:
        """(附近有没有这部片, 跟着去哪)."""
        maps = (self._film,) if is_side_pack(row.name) else (self._beside, self._film)
        folder = _parent(row.path)
        below: tuple[str, ...] = ()
        while folder != "/":
            for targets in maps:
                found = targets.get((folder, key))
                if found is None:
                    continue
                target = next(iter(found)) if len(found) == 1 else None
                if target is not None:
                    target = _Target(target.kind, target.number, (*target.folders, *below))
                return True, target
            name = folder.rsplit("/", 1)[-1]
            folder, below = _parent(folder), (name, *below)
            # 子文件夹 (预览图等) 只在上级是这部片自己的文件夹或其中的版本文件夹时才算它的.
            if not any(key in match_key(name) for name in folder.split("/")[-2:]):
                break
        return False, None


def build_plan(
    files: Iterable[FileRow],
    classifier: Classifier,
    *,
    scope: Scope,
    layout: ArchiveLayout,
    versions: Versions,
    films: Mapping[str, FilmFacts],
    marks: Mapping[str, FileMark],
    packed: Mapping[str, str],
    copying: bool = False,
    only_copy: Mapping[str, str] = MappingProxyType({}),
    restoring: Mapping[str, str] = MappingProxyType({}),
    replaced: Mapping[tuple[str, int], str] = MappingProxyType({}),
) -> Plan:
    """``packed``: 哪些文件原样装在重新打包的新包里 (文件 id → 新包的文件 id).

    ``copying``: 复制归档方式. ``only_copy`` 与 ``restoring``: ``only_in_archive`` 的结果.
    """
    every = list(files)
    rows = [row for row in every if not row.is_dir and scope.covers(row.path)]
    copied = already_copied(rows, marks, scope, packed, replaced) if copying else {}
    builder = _PlanBuilder(
        rows,
        classifier,
        scope=scope,
        layout=layout,
        versions=versions,
        films=films,
        copying=copying,
        only_copy=only_copy,
        restoring=restoring,
        copied=copied,
    )
    builder.junk()
    originals = [locate(row, marks.get(row.id), scope, versions) for row in rows if row.category in FILM_CATEGORIES]
    copy_ids = builder.identical(originals, packed)
    builder.organize([f for f in originals if f.row.id not in copy_ids and f.row.id not in copied], marks)
    builder.follow_copied(originals)
    builder.loose_files(originals)
    builder.number_packs(originals)
    builder.restore(every)
    return builder.plan


class _PlanBuilder:
    """``build_plan`` 的各步. 步骤之间有先后: 先占到目标位置的那一步生效."""

    def __init__(
        self,
        rows: list[FileRow],
        classifier: Classifier,
        *,
        scope: Scope,
        layout: ArchiveLayout,
        versions: Versions,
        films: Mapping[str, FilmFacts],
        copying: bool,
        only_copy: Mapping[str, str],
        restoring: Mapping[str, str],
        copied: Mapping[str, FileRow],
    ) -> None:
        self._rows = rows
        self._classifier = classifier
        self._scope = scope
        self._layout = layout
        self._versions = versions
        self._films = films
        self._copying = copying
        self._only_copy = only_copy
        self._restoring = restoring
        self._copied = copied
        """归档里已经有副本的: 文件 id → 副本."""
        self._by_path = {row.path: row for row in rows}
        self._targets: dict[str, FileRow] = {}
        """这份清单里要移到各位置的文件."""
        self._followers = _Followers(scope.archive)
        self._film_targets: dict[str, _Target] = {}
        """番号比对键 → 核实过的片的番号文件夹 (单独存放的字幕用)."""
        self.plan = Plan(copied=len(copied), unreturned=len(restoring))

    def _outside(self, row: FileRow) -> bool:
        return self._copying and not self._scope.archived(row.path)

    def _occupant(self, step: MoveStep) -> FileRow | None:
        """已经在或将要移到这个位置的别的文件."""
        row = self._targets.get(step.target_path) or self._by_path.get(step.target_path)
        return row if row is not None and row.id != step.file.id else None

    def _place(self, step: MoveStep) -> bool:
        """列进清单; 位置被别的文件占着时不动, 返回 ``False``."""
        if step.file.path == step.target_path:
            return True
        if self._outside(step.file):
            step = replace(step, copy=True)
        if self._occupant(step) is not None:
            self.plan.blocked.append(Blocked(step.file, step.target_path))
            return False
        self._targets[step.target_path] = step.file
        self.plan.moves.append(step)
        return True

    def _place_subtitle(self, step: MoveStep) -> None:
        content = _content_key(step.file)
        for order in count(2):
            other = self._occupant(step)
            if other is None:
                self._place(step)
                return
            if content is not None and content == _content_key(other) and step.file.id not in self._only_copy:
                kept = self._outside(step.file)
                self.plan.deletes.append(DeleteStep(Cloud115PlanKind.IDENTICAL, step.file, keeper=other, kept=kept))
                return
            step = replace(step, name=_numbered(archived_name(step.file, step.number), order))

    def junk(self) -> None:
        in_film_folder = _in_film_folder(self._rows, self._classifier, self._scope)
        for row in self._rows:
            if self._scope.reviewing(row.path) or row.id in self._copied or row.id in self._only_copy:
                continue
            if row.category == Cloud115Category.JUNK.value and not row.hold and in_film_folder(row):
                hit = self._classifier.junk_hit(row.name, row.size)
                step = DeleteStep(Cloud115PlanKind.JUNK, row, junk=hit, kept=self._outside(row))
                self.plan.deletes.append(step)

    def identical(self, originals: Sequence[LocatedFile], packed: Mapping[str, str]) -> set[str]:
        """内容重复的 (装进新包的与别处另有一份的). 返回这些文件的 id, 它们不再归档."""
        copy_ids: set[str] = set()
        by_id = {row.id: row for row in self._rows}
        free = [file for file in originals if not file.reviewing and file.row.id not in self._copied]
        for file in free:
            pack = by_id.get(packed.get(file.row.id, ""))
            if pack is not None and not file.row.hold and file.row.id not in self._only_copy:
                copy_ids.add(file.row.id)
                kept = self._outside(file.row)  # 新包不在归档里时原件也在归档外
                step = DeleteStep(Cloud115PlanKind.IDENTICAL, file.row, keeper=pack, in_pack=True, kept=kept)
                self.plan.deletes.append(step)
        for copy, keeper in _copies((f for f in free if f.row.id not in copy_ids), self._scope):
            copy_ids.add(copy.id)
            if not copy.hold and copy.id not in self._only_copy:
                step = DeleteStep(Cloud115PlanKind.IDENTICAL, copy, keeper=keeper, kept=self._outside(copy))
                self.plan.deletes.append(step)
        return copy_ids

    def organize(self, originals: Sequence[LocatedFile], marks: Mapping[str, FileMark]) -> None:
        """按番号归档视频与压缩包, 同时记下跟着走的文件去哪."""
        groups: dict[str, list[LocatedFile]] = {}
        for file in originals:
            number = file.row.effective_number
            if number is not None:
                groups.setdefault(match_key(number), []).append(file)
        for key, members in sorted(groups.items()):
            number = Counter((f.row.effective_number or "").upper() for f in members).most_common(1)[0][0]
            for file in sorted(members, key=lambda f: f.row.path):
                self._organize_file(key, number, file, marks)

    def _organize_file(self, key: str, number: str, file: LocatedFile, marks: Mapping[str, FileMark]) -> None:
        scope, layout = self._scope, self._layout
        known = self._films.get(key)
        facts = known or UNKNOWN_FILM
        row, seller = file.row, self._versions.seller(file.origin)
        if file.verified:
            kind, film_folder = _organize_kind(facts), layout.folders(number, facts, seller)
            self._film_targets.setdefault(key, _Target(kind, number, film_folder))
        if not file.verified or file.version is None:
            kind = Cloud115PlanKind.ORGANIZE_UNVERIFIED
            film_folder = layout.unverified_folders(number, facts, seller)
        review = not file.reviewing and file.needs_review(scope)
        if file.reviewing:
            kind = Cloud115PlanKind.APPROVED
        elif review:
            kind, film_folder = Cloud115PlanKind.REVIEW, None
        target = None
        unknown = known is None and not file.verified and row.category == Cloud115Category.ARCHIVE.value
        if row.hold or unknown or (file.reviewing and (row.id in self._only_copy or row.id in self._restoring)):
            pass
        elif file.undecided and not file.reviewing and scope.archived(row.path):
            self.plan.in_place += 1  # 审核过的, 或用户直接放进归档的: 不知道来源也不再动
        else:
            if film_folder is None:
                folders = (layout.root, REVIEW, *_parent(row.path).strip("/").split("/"))
            elif file.version is not None:
                folders = (*film_folder, file.version.folder)
            else:
                folders = (*film_folder, *_kept_folder(file, key, scope))
            named = _cased(row, marks.get(row.id))
            name = named.name if review or file.undecided else archived_name(named, number)
            step = MoveStep(kind, row, number, folders, name)
            if self._place(step):
                target = _Target(kind, number, folders)
                self.plan.in_place += row.path == step.target_path
        self._followers.film(row, key, target, film_folder)

    def follow_copied(self, originals: Sequence[LocatedFile]) -> None:
        """影片已经复制过的, 后来才有的字幕等仍跟到副本所在的文件夹去."""
        for file in originals:
            row, number = file.row, file.row.effective_number
            there = self._copied.get(row.id)
            if number is None or there is None:
                continue
            key, facts = match_key(number), self._films.get(match_key(number), UNKNOWN_FILM)
            kind = _organize_kind(facts) if file.verified else Cloud115PlanKind.ORGANIZE_UNVERIFIED
            seller = self._versions.seller(file.origin)
            film_folder = None
            if self._scope.reviewing(there.path):
                kind = Cloud115PlanKind.REVIEW  # 副本还等看过: 后跟的字幕等算在「放到待审核」里
            else:
                film_folder = (
                    self._layout.folders(number, facts, seller)
                    if file.verified
                    else self._layout.unverified_folders(number, facts, seller)
                )
            folders = tuple(_parent(there.path).strip("/").split("/"))
            self._followers.film(row, key, _Target(kind, number.upper(), folders), film_folder)
            if file.verified and film_folder is not None:
                self._film_targets.setdefault(key, _Target(kind, number.upper(), film_folder))

    def loose_files(self, originals: Sequence[LocatedFile]) -> None:
        """影片以外认得出番号的文件: 跟着同一文件夹的影片走; 单独存放的字幕移到番号文件夹."""
        scope, layout = self._scope, self._layout
        subtitles = self._versions.named(SUBTITLE)
        handled = {step.file.id for step in (*self.plan.moves, *self.plan.deletes)} | {f.row.id for f in originals}
        for row in self._rows:
            number = row.effective_number
            if number is None or row.id in handled or row.id in self._copied or row.hold:
                continue
            if row.category == Cloud115Category.JUNK.value:
                continue
            key = match_key(number)
            beside, target = self._followers.of(row, key)
            if beside:
                if target is not None:
                    self._place(MoveStep(target.kind, row, target.number, target.folders, row.name))
            elif (
                subtitles is not None
                and row.category == Cloud115Category.SUBTITLE.value
                and not scope.archived(row.path)
                and scope.verified(row.path, row.manual_number)
            ):
                film = self._film_targets.get(key)
                facts = self._films.get(key, UNKNOWN_FILM)
                film = film or _Target(_organize_kind(facts), number.upper(), layout.folders(number, facts))
                folders = (*film.folders, subtitles.folder)
                self._place_subtitle(MoveStep(film.kind, row, film.number, folders, archived_name(row, film.number)))

    def number_packs(self, originals: Sequence[LocatedFile]) -> None:
        plan = self.plan
        listed = {step.file.id for step in (*plan.moves, *plan.deletes)} | {item.file.id for item in plan.blocked}
        for file in originals:
            row, number = file.row, file.row.effective_number
            if number is None or row.id in listed or row.hold or file.reviewing or not self._scope.archived(row.path):
                continue
            folders = tuple(_parent(row.path).strip("/").split("/"))
            if (name := unnumbered_pack(row.name, folders[-1], number)) is not None:
                self._place(MoveStep(Cloud115PlanKind.NUMBER_PACKS, row, number, folders, name))

    def restore(self, every: Sequence[FileRow]) -> None:
        """复制归档: 只在归档里有的, 复制回原文件夹. ``every`` 含范围外与文件夹."""
        anywhere = {row.path: row for row in every}
        by_file = {row.id: row for row in every}
        # 原位置被别的文件占着的唯一一份也要报出来 (位置被占).
        occupied = {file_id: origin for file_id, origin in self._only_copy.items() if origin in anywhere}
        for file_id, origin in sorted({**occupied, **self._restoring}.items(), key=lambda item: item[1]):
            row = by_file[file_id]
            if row.hold:
                self.plan.restore_held += 1
                continue
            if origin in anywhere or origin in self._targets:
                self.plan.blocked.append(Blocked(row, origin))
                continue
            folders = tuple(_parent(origin).strip("/").split("/"))
            name = origin.rsplit("/", 1)[-1]
            number = row.effective_number or ""
            self._targets[origin] = row
            step = MoveStep(Cloud115PlanKind.RESTORE_ORIGINALS, row, number, folders, name, copy=True)
            self.plan.moves.append(step)


class MovedAway(NamedTuple):
    """本软件从归档外移进归档、没撤销的文件里还没回去的两类: 文件 id → 原来的路径."""

    only_copy: dict[str, str]
    """归档外没有同内容文件的: 不删、不审核通过、不打包."""
    restoring: dict[str, str]
    """要复制回去的: 原路径现在空着、没复制回去过. 和别处有没有同内容无关."""


def only_in_archive(
    rows: Iterable[FileRow],
    marks: Mapping[str, FileMark],
    scope: Scope,
    moved_in: Collection[str],
    restored: Collection[str],
    unrenamed: Collection[str] = (),
) -> MovedAway:
    """``restored``: 「复制回原文件夹」做过的目标路径; ``unrenamed``: 其中 115 改了写法、还没改回名字的.

    原位置不在整理范围里时索引看不到那里: 复制回去过就算回去了, 停在改名前的除外.
    """
    files = [row for row in rows if not row.is_dir]
    outside = [row for row in files if not scope.archived(row.path)]
    contents = {key for row in outside if (key := _content_key(row)) is not None}
    paths = {row.path for row in outside}
    folded = {row.path.casefold() for row in outside}
    found = MovedAway({}, {})
    for row in files:
        mark = marks.get(row.id)
        origin = mark.origin if mark is not None else None
        if row.id not in moved_in or origin is None or not scope.archived(row.path) or scope.archived(origin):
            continue
        key = _content_key(row)
        there = key in contents if key is not None else origin in paths
        # 复制回去了但停在改名前 (115 把扩展名变了小写): 还要接着改.
        halfway = origin in restored and origin not in paths and (origin in unrenamed or origin.casefold() in folded)
        done = origin in restored and not halfway and (there or not scope.covers(origin))
        if not there and not done:
            found.only_copy[row.id] = origin
        if origin not in paths and not done:
            found.restoring[row.id] = origin
    return found


def _cased(row: FileRow, mark: FileMark | None) -> FileRow:
    """115 复制出来的文件扩展名会变小写: 和原件名只差大小写时用原来的写法."""
    if mark is None or mark.origin is None:
        return row
    name = mark.origin.rsplit("/", 1)[-1]
    return replace(row, name=name) if name != row.name and name.casefold() == row.name.casefold() else row


def already_copied(
    rows: Collection[FileRow],
    marks: Mapping[str, FileMark],
    scope: Scope,
    packed: Mapping[str, str],
    replaced: Mapping[tuple[str, int], str],
) -> dict[str, FileRow]:
    """归档外、内容已经在归档里的文件 → 归档里的那一份 (同内容的文件, 或装着它的新包).

    ``replaced``: 重新打包时用过的原文件内容 (SHA-1, 大小) → 新包的文件 id. 没有 SHA-1 的按归档里某一份记的
    「归档前位置」等于它的路径认.
    """
    inside = sorted((row for row in rows if scope.archived(row.path)), key=lambda row: row.path)
    by_id = {row.id: row for row in inside}
    by_content: dict[tuple[str, int], FileRow] = {}
    by_origin: dict[str, FileRow] = {}
    for row in inside:
        if (key := _content_key(row)) is not None:
            by_content.setdefault(key, row)
        if (mark := marks.get(row.id)) is not None and mark.origin is not None:
            by_origin.setdefault(mark.origin, row)
    found: dict[str, FileRow] = {}
    for row in rows:
        if scope.archived(row.path):
            continue
        key = _content_key(row)
        there = by_content.get(key) if key is not None else by_origin.get(row.path)
        there = there or by_id.get(packed.get(row.id, ""))
        if there is None and key is not None:
            there = by_id.get(replaced.get(key, ""))
        if there is not None:
            found[row.id] = there
    return found
