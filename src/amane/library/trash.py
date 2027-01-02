"""库内回收目录 ``.amane_trash`` 的读写: 整理替换图片时挪入旧文件, 列出与还原.

挪入按批次归档, 一个任务一个批次目录, 目录内带清单文件 ``.amane-batch.json``.
没有清单的目录是历史遗留内容, 不在此处列出与还原, 由清理面板处置.
删除任务与零散删除的批次 (类型 ``delete``) 由 ``recycle.py`` 写入, 同样在这里列出与还原.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath

import structlog
from pydantic import BaseModel

from .. import failures
from ..utils.path import is_descendant, path_key
from ..utils.settle import write_in_thread
from ..utils.threads import in_thread
from . import fsops, op_intents
from .journal import get_journal
from .recycle import (
    BATCH_MANIFEST_NAME,
    BATCH_META_NAMES,
    TrashBatchKind,
    TrashBatchManifest,
    discard_if_unused,
    is_reparse,
    note_side_trash,
    read_manifest,
    trash_location,
    unstaged_name,
    write_ignore_file,
)
from .rules import TRASH_DIRNAME

logger = structlog.get_logger()

_WIN_NOT_SAME_DEVICE = 17

BATCH_NAME_FORMAT = "%Y%m%d-%H%M%S"
IMAGE_TRASH_LIST_LIMIT = 5000
"""单次列出的文件条数上限."""


@dataclass
class TrashBatch:
    """一次任务的回收批次, 任务内所有视频共用同一个对象.

    批次目录名取任务开始的本地时间; 同一个回收目录里已有同名目录 (同秒的另一个任务) 时加数字后缀.
    目录与清单在该回收目录首次挪入文件时创建.
    """

    kind: TrashBatchKind
    started_at: datetime
    _names: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def start(cls, kind: TrashBatchKind = TrashBatchKind.UNKNOWN) -> TrashBatch:
        return cls(kind=kind, started_at=datetime.now().astimezone())

    def directory(self, trash_dir: Path) -> Path:
        """``trash_dir`` 下本批次的目录; 不存在时创建并写入清单."""
        with self._lock:
            key = str(trash_dir)
            name = self._names.get(key)
            # (fork) 批次目录没了 (回收站清空过、空批次删掉了) 就换一个新的, 不能往没有清单的目录里挪
            if name is None or not (trash_dir / name / BATCH_MANIFEST_NAME).is_file():
                base = self.started_at.strftime(BATCH_NAME_FORMAT)
                name = base
                suffix = 0
                while True:
                    try:
                        fsops.mkdir(trash_dir / name, parents=True, exist_ok=False)
                        break
                    except FileExistsError:
                        suffix += 1
                        name = f"{base}-{suffix}"
                manifest = TrashBatchManifest(kind=self.kind, started_at=self.started_at)
                manifest_path = trash_dir / name / BATCH_MANIFEST_NAME
                fsops.create(
                    manifest_path, lambda: manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
                )
                self._names[key] = name
            return trash_dir / name


_trash_location = trash_location


def _unique(path: Path) -> Path:
    """路径已被占用时在扩展名前加 `` (1)``、`` (2)``…"""
    if not os.path.lexists(path):
        return path
    counter = 1
    while True:
        candidate = path.with_name(f"{path.stem} ({counter}){path.suffix}")
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


_is_cross_device = fsops.is_cross_device


def _move(source: Path, dest: Path) -> None:
    """同盘改名, 只有跨设备时才复制; 目标已存在抛 ``FileExistsError``. 实现见 ``fsops.raw_move``."""
    fsops.raw_move(source, dest)


def move_to_trash(target: Path, batch: TrashBatch, library_root: Path | None) -> Path:
    """把已存在的 ``target`` 挪进回收目录并返回新位置. 失败抛 ``OSError``, ``target`` 保持原样."""
    trash_dir, relative = _trash_location(target, library_root)
    dest = _unique(batch.directory(trash_dir) / relative)
    fsops.mkdir(dest.parent, library_root=library_root)
    op_intents.note_move(target, dest)  # (fork) 手动操作的意图记录
    fsops.move(target, dest, library_root=library_root, mover=_move)
    # (fork) 库外的回收目录. 测试模式下不写: 这个文件不在记账里, 撤回时会让回收目录删不掉.
    if not get_journal().active and (library_root is None or trash_dir != library_root / TRASH_DIRNAME):
        write_ignore_file(trash_dir)
        note_side_trash(trash_dir)
    logger.info("moved to trash", source=str(target), dest=str(dest))
    return dest


def drop_empty_batch(trashed: Path, original: Path, library_root: Path | None) -> None:
    """(fork) ``trashed`` 放回原处之后: 它所在的批次只剩清单就整个删掉."""
    trash_dir, _ = _trash_location(original, library_root)
    batch_dir = trash_dir / trashed.relative_to(trash_dir).parts[0]
    folder = trashed.parent
    while folder != batch_dir:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent
    discard_if_unused(batch_dir)


def undo_trash(trashed: Path, original: Path, *, library_root: Path | None = None) -> str | None:
    """把 ``move_to_trash`` 挪走的文件放回原位; 原位残留的半成品先删除.

    (fork) 放回失败时返回说明 (文件现在在哪) 并进告警栏; 放回了返回 ``None``.
    """
    try:
        fsops.remove(original, library_root=library_root, missing_ok=True)
        fsops.move(trashed, original, library_root=library_root, mover=_move)
    except OSError as exc:
        logger.error("undo trash failed", trashed=str(trashed), original=str(original), error=str(exc))
        return _left_in_trash(trashed, original, exc)
    return None


def _left_in_trash(trashed: Path, original: Path, error: OSError) -> str:
    """(fork) 原位的文件没能放回: 告诉用户它在回收目录的哪里."""
    message = f"{original} 没能放回原位, 现在在回收目录 {trashed} ({failures.reason_of(error)})"
    failures.item(
        "left_in_trash", original, "有 {n} 个文件留在回收目录没放回", f"{original}: {message}", hint="请从回收站还原"
    )
    return message


class TrashEntry(BaseModel):
    path: str
    """相对批次目录, 即原位置相对库根的路径; 一律 `/` 分隔."""
    size: int
    original_exists: bool
    """原位置现在是否有文件."""


class TrashBatchListing(BaseModel):
    name: str
    manifest: TrashBatchManifest
    entries: list[TrashEntry]


class ImageTrashListing(BaseModel):
    batches: list[TrashBatchListing]
    truncated: bool = False
    """文件数超过上限, 只给出最近的部分."""


class RestoreItem(BaseModel):
    batch: str
    path: str


class RestoreOutcome(StrEnum):
    RESTORED = "restored"
    MISSING = "missing"
    FAILED = "failed"


class RestoreResult(BaseModel):
    batch: str
    path: str
    outcome: RestoreOutcome
    error: str | None = None


def _same_file(left: Path, right: Path) -> bool:
    """按解析后的路径与平台大小写规则比较两个路径是否指向同一文件."""
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


_read_manifest = read_manifest


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _batch_files(batch_dir: Path) -> list[Path]:
    """批次目录内的普通文件 (不含清单与符号链接), 按路径排序; 不进入目录链接."""
    files: list[Path] = []
    for dirpath, dirs, names in os.walk(batch_dir, followlinks=False):
        # Windows 的 junction 不是符号链接, ``os.walk`` 会进入; 它可能指向回收目录之外.
        dirs[:] = [name for name in dirs if not _is_link(Path(dirpath) / name)]
        for name in names:
            path = Path(dirpath) / name
            if path.parent == batch_dir and name in BATCH_META_NAMES:
                continue
            if path.is_symlink():
                continue
            files.append(path)
    return sorted(files)


@in_thread
def list_image_trash(library_root: Path, *, limit: int = IMAGE_TRASH_LIST_LIMIT) -> ImageTrashListing:
    """列出库根回收目录下带清单的批次里的文件; 批次按开始时间倒序."""
    trash_dir = library_root / TRASH_DIRNAME
    found: list[tuple[str, TrashBatchManifest]] = []
    try:
        children = [child for child in trash_dir.iterdir() if child.is_dir() and not is_reparse(child)]
    except OSError:
        children = []
    for child in children:
        manifest = _read_manifest(child)
        if manifest is not None:
            found.append((child.name, manifest))
    found.sort(key=lambda item: (item[1].started_at, item[0]), reverse=True)

    batches: list[TrashBatchListing] = []
    remaining = limit
    truncated = False
    for name, manifest in found:
        batch_dir = trash_dir / name
        entries: list[TrashEntry] = []
        for file in _batch_files(batch_dir):
            if remaining <= 0:
                truncated = True
                break
            relative = file.relative_to(batch_dir)
            try:
                size = file.stat().st_size
            except OSError:
                continue
            entries.append(
                TrashEntry(
                    path=relative.as_posix(),
                    size=size,
                    original_exists=os.path.lexists(library_root / relative.with_name(unstaged_name(relative.name))),
                )
            )
            remaining -= 1
        if entries:
            batches.append(TrashBatchListing(name=name, manifest=manifest, entries=entries))
        if truncated:
            break
    return ImageTrashListing(batches=batches, truncated=truncated)


def _resolve_restore(library_root: Path, item: RestoreItem) -> tuple[Path, Path, list[str]]:
    """校验条目并返回 (回收文件, 原位置, 路径分量). 不合法抛 ``ValueError``."""
    trash_dir = library_root / TRASH_DIRNAME
    name = item.batch
    if not name or name in {".", ".."} or any(ch in name for ch in "/\\:"):
        raise ValueError(f"批次名不合法: {name!r}")
    raw = item.path
    if not raw or "\\" in raw or raw.startswith("/") or PurePosixPath(raw).is_absolute() or ":" in raw.split("/")[0]:
        raise ValueError(f"路径不合法: {raw!r}")
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"路径不合法: {raw!r}")
    if len(parts) == 1 and parts[0] in BATCH_META_NAMES:
        raise ValueError("不能还原批次清单")
    if parts[0] == TRASH_DIRNAME:
        raise ValueError("不能还原到回收目录内")
    batch_dir = trash_dir / name
    source = batch_dir.joinpath(*parts)
    # 旧的弃置记录是按暂存名收进来的: 放回时用原名.
    dest = library_root.joinpath(*parts[:-1], unstaged_name(parts[-1]))
    return source, dest, parts


def _prune_after_restore(restored_dir: Path, batch_dir: Path, library_root: Path) -> None:
    """从本次还原的回收文件所在目录逐级向上删除已空的目录, 到批次目录为止 (不含); 随后批次里只剩清单时删除批次目录.

    不遍历批次目录树: 只触碰刚腾空的一条路径, 目录链接与其它残留内容不受影响.
    """
    if _read_manifest(batch_dir) is None:
        return
    current = restored_dir
    while current != batch_dir and batch_dir in current.parents:
        try:
            fsops.rmdir(current, library_root=library_root)
        except OSError:
            break
        current = current.parent
    try:
        remaining = [child.name for child in batch_dir.iterdir()]
    except OSError:
        return
    if remaining and set(remaining) <= BATCH_META_NAMES:
        try:
            with failures.watch("trash_prune", "回收站的空批次目录清不掉"):
                for name in remaining:
                    fsops.remove(batch_dir / name, library_root=library_root)
                fsops.rmdir(batch_dir, library_root=library_root)
        except OSError as exc:
            logger.warning("trash batch cleanup failed", batch=str(batch_dir), error=str(exc))


def _restore_one(library_root: Path, item: RestoreItem, batch: TrashBatch) -> tuple[RestoreResult, Path | None]:
    """返回结果与成功还原时的回收文件原位置 (供事后清理空目录)."""

    def result(outcome: RestoreOutcome, error: str | None = None) -> tuple[RestoreResult, Path | None]:
        return RestoreResult(batch=item.batch, path=item.path, outcome=outcome, error=error), None

    try:
        source, dest, _parts = _resolve_restore(library_root, item)
    except ValueError as exc:
        return result(RestoreOutcome.FAILED, str(exc))
    trash_dir = library_root / TRASH_DIRNAME
    batch_dir = trash_dir / item.batch
    # 按解析后的路径判断: 大小写变体与别名写法不能绕过字面前缀检查.
    if is_descendant(dest, trash_dir):
        return result(RestoreOutcome.FAILED, "不能还原到回收目录内")
    if not os.path.lexists(source):
        return result(RestoreOutcome.MISSING)
    if is_reparse(batch_dir):
        return result(RestoreOutcome.FAILED, "批次目录是链接")
    if _read_manifest(batch_dir) is None:
        return result(RestoreOutcome.FAILED, "批次没有清单")
    if source.is_symlink() or not source.is_file():
        return result(RestoreOutcome.FAILED, "回收项不是普通文件")
    if not (is_descendant(source, batch_dir) and is_descendant(batch_dir, trash_dir)):
        return result(RestoreOutcome.FAILED, "回收项位于批次目录之外")
    if not is_descendant(dest, library_root):
        return result(RestoreOutcome.FAILED, "原位置位于库根之外")
    if _same_file(source, batch_dir / BATCH_MANIFEST_NAME):
        return result(RestoreOutcome.FAILED, "不能还原批次清单")
    if dest.is_dir() and not dest.is_symlink():
        return result(RestoreOutcome.FAILED, "原位置是目录")

    displaced: Path | None = None
    stuck = ""  # (fork)
    try:
        if os.path.lexists(dest):
            displaced = move_to_trash(dest, batch, library_root)
        fsops.mkdir(dest.parent, library_root=library_root)
        fsops.move(source, dest, library_root=library_root, mover=_move)
    except OSError as exc:
        if displaced is not None and not os.path.lexists(dest):
            try:
                fsops.move(displaced, dest, library_root=library_root, mover=_move)
            except OSError as undo_exc:
                logger.error("restore rollback failed", dest=str(dest), displaced=str(displaced), error=str(undo_exc))
                stuck = f"; 原来在原位置的文件: {_left_in_trash(displaced, dest, undo_exc)}"
        return result(RestoreOutcome.FAILED, f"{exc}{stuck}")
    return RestoreResult(batch=item.batch, path=item.path, outcome=RestoreOutcome.RESTORED), source


@write_in_thread
def restore_from_trash(library_root: Path, items: Sequence[RestoreItem], batch: TrashBatch) -> list[RestoreResult]:
    """逐条还原. 原位置已有文件时先挪进 ``batch`` (类型应为还原), 因此还原可撤销.

    还原后只剩清单的批次目录一并删除. 逐条独立, 单条失败不影响其余; 原位置重复的条目只还原第一条.
    """
    results: list[RestoreResult] = []
    restored_dirs: list[tuple[Path, Path]] = []
    trash_dir = library_root / TRASH_DIRNAME
    claimed: set[str] = set()
    for item in items:
        try:
            _source, dest, _parts = _resolve_restore(library_root, item)
        except ValueError:
            pass
        else:
            # 同一请求里多个批次的同一原位置只还原第一条: 后一条会把前一条刚还原的文件当作「原位置已有文件」挪走.
            key = path_key(dest)
            if key in claimed:
                results.append(
                    RestoreResult(
                        batch=item.batch, path=item.path, outcome=RestoreOutcome.FAILED, error="本次请求中原位置重复"
                    )
                )
                continue
            claimed.add(key)
        outcome, source = _restore_one(library_root, item, batch)
        results.append(outcome)
        if source is not None:
            restored_dirs.append((source.parent, trash_dir / item.batch))
    for restored_dir, batch_dir in restored_dirs:
        _prune_after_restore(restored_dir, batch_dir, library_root)
    return results
