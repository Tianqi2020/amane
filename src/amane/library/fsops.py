"""媒体库路径上的写盘原语. 测试模式关闭时直通原操作 (删除除外, 见下); 开启时先记账再动磁盘, 且从不真删文件.

所有作用于媒体库路径的写盘 (整理、写 NFO / 图片 / 链接、删除、回收站) 都经这里, 以便撤回:

- ``move`` 记 (原路径, 新路径).
- ``create`` 只在目标原本不存在时使用, 记指纹; 撤回只删指纹一致的产物.
- ``remove`` / ``remove_tree`` 不删, 挪进存放处 (``.amane_undo``) 并记下位置. 测试模式关闭时同样不永久删除:
  同卷改名挪进库内回收目录 (``.amane_trash/{批次}/{相对库根的路径}``, 见 ``recycle.py``), 之后可经回收站还原;
  挪不动 (跨卷、权限、路径过长) 抛 ``OSError`` 由调用方记失败, 不退回永久删除. 没有库根的目标 (链接树里由
  amane 生成的链接与 strm 指针, 没有数据) 才直接删除.
- ``purge`` 是唯一的永久删除: 只用于清理回收目录里已经挪进来的内容, 写清理记录; 测试模式开启时仍挪进存放处.
- ``mkdir`` 逐级记下本次新建的目录; ``rmdir`` 记下被剪掉的目录.

存放处: 目标在 ``library_root`` 内 → ``{库根}/.amane_undo/{seq}-{随机后缀}/{相对库根的路径}``;
否则 (链接树等) → ``{目标所在目录}/.amane_undo/{seq}-{随机后缀}/{文件名}``. 每条一个独占创建的目录, 不会重名.

撤回的实现见 ``undo.py``, 账本格式见 ``journal.py``.

成果清单 (``outputs.py``, 第三层): ``create`` / ``move`` / ``remove`` / ``remove_tree`` 在磁盘动作**成功之后** (半成功按实况)
追加一行, 测试模式开或关都记; 记清单失败只记日志与计数, 不影响写盘. ``mkdir`` / ``rmdir`` 不记 (目录不是成果); 回收目录 / 存放处里的 ``purge`` 也不记.
``raw_move`` / ``staged_copy`` 是不记账的底层挪动, 只给本模块与撤回用.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
import stat
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

import structlog

from .. import (
    failures,
    task_issues,  # (fork)
)
from ..concurrency import stall  # (fork, Q425)
from ..utils.path import is_name_surrogate, is_name_surrogate_dir, is_volume_mount, link_target
from . import outputs
from .journal import JournalOp, fingerprint_of, get_journal
from .recycle import (
    PurgeRecord,
    RecycleBatch,
    append_purge_record,
    default_batch,
    in_store,
    is_reparse,
    recycle,
    store_refusal,
    tree_size,
)
from .rules import PART_SUFFIX, TRASH_DIRNAME, UNDO_DIRNAME

logger = structlog.get_logger()

type Mover = Callable[[Path, Path], None]


_WIN_NOT_SAME_DEVICE = 17
_COPY_CHUNK = 1024 * 1024
"""(fork) 要报进展的复制一次读多少."""


def is_cross_device(exc: OSError) -> bool:
    """改名因源与目标不在同一设备而失败 (POSIX 的 EXDEV, Windows 的 ERROR_NOT_SAME_DEVICE)."""
    if exc.errno == errno.EXDEV:
        return True
    return sys.platform == "win32" and getattr(exc, "winerror", None) == _WIN_NOT_SAME_DEVICE


def rebased_link_target(source: Path, dest: Path) -> Path:
    """把 ``source`` 这个符号链接挪到 ``dest`` 时, 新链接该写的目标, 使它仍指向原来的东西 (Q82).

    绝对目标原样保留. 相对目标是相对链接所在目录的: 先按 ``source`` 的目录算出它指向的绝对位置 (只做路径运算, 不解析
    链接, 目标不存在也一样), 再换成相对 ``dest`` 目录的写法; 两者不在同一个盘 (Windows 跨盘符) 时只能写绝对路径.
    """
    target = link_target(source)
    if target.is_absolute():
        return target
    pointed = os.path.normpath(source.parent.absolute() / target)
    try:
        return Path(os.path.relpath(pointed, dest.parent.absolute()))
    except ValueError:
        return Path(pointed)


@stall.watching
def raw_move(source: Path, dest: Path) -> None:
    """不记账的挪动, 绝不覆盖: 目标已存在一律抛 ``FileExistsError``.

    同盘改名; 只有跨设备时才退回别的办法, 其它 ``OSError`` (权限、占用等) 原样抛出:
    文件复制 (独占创建目标) 后删源, 符号链接重建链接, 目录不支持跨设备 (抛 ``OSError``, 不删一半).
    """
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "目标已存在", str(dest))
    try:
        source.rename(dest)
    except OSError as exc:
        if not is_cross_device(exc):
            raise
    else:
        return
    if source.is_symlink():
        dest.symlink_to(rebased_link_target(source, dest))
        source.unlink()
        return
    if source.is_dir():
        raise OSError(errno.EXDEV, "不支持跨设备移动目录", str(source))
    try:
        with source.open("rb") as reader, dest.open("xb") as writer:
            shutil.copyfileobj(_Beating(reader), writer)
    except FileExistsError:
        raise
    except OSError:
        # 复制中途失败: 删除自己创建的半成品, 源保持不动.
        dest.unlink(missing_ok=True)
        raise
    shutil.copystat(source, dest)
    source.unlink()


class _Beating:
    """(fork, Q425) 给 ``shutil.copyfileobj`` 用的读端: 每读一块报一次进展, 大文件不会被当成卡住."""

    def __init__(self, reader: IO[bytes]) -> None:
        self._reader = reader

    def read(self, size: int = -1, /) -> bytes:
        stall.beat()
        return self._reader.read(size)


def copy_content(source: Path, target: Path) -> None:
    """(fork, Q425) 同 ``shutil.copyfile`` (只复制内容, 目标已存在就覆盖), 每块报一次进展."""
    with source.open("rb") as reader, target.open("wb") as writer:
        shutil.copyfileobj(_Beating(reader), writer)


def part_path(dest: Path) -> Path:
    """跨卷挪动时 ``dest`` 的临时文件路径 (同目录, ``.<名字>.amane-part``)."""
    return dest.with_name(f".{dest.name}{PART_SUFFIX}")


@stall.watching
def staged_move(source: Path, dest: Path, *, on_chunk: Callable[[], None] | None = None) -> None:
    """``move(mover=...)`` 用的挪动: 目标上永远不会出现半截的正式文件.

    同卷是一次原子改名. 跨卷先完整复制到目标目录的临时名 (``part_path``), flush 并 fsync 后再 replace
    成正式名, 最后删源. 目标已存在一律抛 ``FileExistsError``, 不覆盖. 中途失败只留临时文件 (已清掉自己的半成品),
    源不动; 只有最后删源这一步失败才会两边都在, 启动对账按大小一致补删源.
    账本里它仍是一条 MOVE (撤回把目标挪回源), 删源不另记.

    (fork) ``on_chunk``: 跨卷复制时同 ``staged_copy``.
    """
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "目标已存在", str(dest))
    try:
        source.rename(dest)
    except OSError as exc:
        if not is_cross_device(exc):
            raise
    else:
        return
    if source.is_symlink():
        dest.symlink_to(rebased_link_target(source, dest))
        source.unlink()
        return
    if source.is_dir():
        raise OSError(errno.EXDEV, "不支持跨设备移动目录", str(source))
    # 临时文件独占创建 (见 staged_copy): 残留的临时文件只由启动对账清, 这里不预删, 以免两个收尾互相踩.
    if on_chunk is None:
        staged_copy(source, dest)
    else:
        staged_copy(source, dest, on_chunk=on_chunk)
    source.unlink()


@stall.watching
def staged_copy(
    source: Path,
    dest: Path,
    *,
    part: Path | None = None,
    on_chunk: Callable[[], None] | None = None,
    digest: hashlib._Hash | None = None,
) -> None:
    """复制方式用的落盘: 先完整写到目标目录的临时名 (``part_path``), fsync 后 replace 成正式名, 目标上不会留半截文件.

    临时文件独占创建, 目标已存在抛 ``FileExistsError``; 失败只清掉自己的临时文件.

    (fork) ``part``: 换一个临时文件名. ``on_chunk``: 每复制一块与改成正式名之前调一次, 它抛异常即中止.
    ``digest``: 把读到的源文件内容顺手喂给它.
    """
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "目标已存在", str(dest))
    part = part or part_path(dest)
    writer = part.open("xb")
    try:
        with source.open("rb") as reader, writer:
            if on_chunk is None and digest is None:
                shutil.copyfileobj(_Beating(reader), writer)
            else:
                while chunk := reader.read(_COPY_CHUNK):
                    stall.beat()
                    writer.write(chunk)
                    if digest is not None:
                        digest.update(chunk)
                    if on_chunk is not None:
                        on_chunk()
            writer.flush()
            os.fsync(writer.fileno())
        shutil.copystat(source, part)
        if os.path.lexists(dest):
            raise FileExistsError(errno.EEXIST, "目标已存在", str(dest))
        if on_chunk is not None:
            on_chunk()
        part.replace(dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


@stall.watching
def write_text_atomic(path: Path, text: str) -> None:
    """(fork) 文本先写到同目录临时名 (``part_path``) 再换名: 写到一半失败 (盘满 / 掉线) 不留半份, 原文件原样."""
    part = part_path(path)
    try:
        part.write_text(text, encoding="UTF-8")
        part.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        raise


def actual_path(path: Path) -> Path:
    """``path`` 在磁盘上的真实写法 (只校正最后一级的大小写); 不存在或无法列目录时原样返回.

    大小写不敏感的文件系统上, 调用方给的名字可能与磁盘上的不同; 账本要记磁盘上的名字, 撤回才不会改名.
    """
    try:
        with os.scandir(path.parent) as it:
            names = [entry.name for entry in it]
    except OSError:
        return path
    if path.name in names:
        return path
    folded = os.path.normcase(path.name)
    for name in names:
        if os.path.normcase(name) == folded:
            return path.with_name(name)
    return path


def _path_move(source: Path, dest: Path) -> None:
    source.move(dest)


@stall.watching
def rename(source: Path, dest: Path) -> None:
    """``Path.rename``, 供 ``move(mover=...)`` 使用: 同盘改名, 目标已存在时按平台报错."""
    source.rename(dest)


def _slot_name(seq: int) -> str:
    """存放目录名: seq 加随机后缀, 不会撞上以前残留的目录."""
    return f"{seq}-{uuid.uuid4().hex[:8]}"


def undo_store(path: Path, seq: int, library_root: Path | None) -> tuple[Path, Path]:
    """返回 (存放处根目录, 条目的存放位置)."""
    if library_root is not None:
        try:
            relative = path.relative_to(library_root)
        except ValueError:
            pass
        else:
            root = library_root / UNDO_DIRNAME
            return root, root / _slot_name(seq) / relative
    root = path.parent / UNDO_DIRNAME
    return root, root / _slot_name(seq) / path.name


@stall.watching
def mkdir(path: Path, *, parents: bool = True, exist_ok: bool = True, library_root: Path | None = None) -> None:
    """语义同 ``Path.mkdir``; 开启记账时逐级记下本次新建的目录."""
    journal = get_journal()
    if not journal.active:
        path.mkdir(parents=parents, exist_ok=exist_ok)
        return
    missing: list[Path] = []
    current = path
    while not os.path.lexists(current) and current != current.parent:
        missing.append(current)
        current = current.parent
    if not missing or (not parents and len(missing) > 1):
        # 已存在或缺上级: 交给原实现给出与关闭时一致的异常.
        path.mkdir(parents=parents, exist_ok=exist_ok)
        return
    for level in reversed(missing):
        seq = journal.begin(JournalOp.MKDIR, path=level, library_root=library_root)
        try:
            level.mkdir()
        except FileExistsError:
            journal.done(seq, ok=False)
            if level == path and not exist_ok:
                raise
        except OSError:
            journal.done(seq, ok=False)
            raise
        else:
            journal.done(seq)


@stall.watching
def rmdir(path: Path, *, library_root: Path | None = None) -> None:
    """语义同 ``Path.rmdir`` (非空抛 ``OSError``); 开启记账时记下被剪掉的目录."""
    journal = get_journal()
    if not journal.active:
        path.rmdir()
        return
    seq = journal.begin(JournalOp.RMDIR, path=path, library_root=library_root)
    existed = os.path.lexists(path)
    try:
        path.rmdir()
    except OSError:
        if os.path.lexists(path) == existed:
            journal.done(seq, ok=False)
        raise
    journal.done(seq)


@stall.watching
def move(
    source: Path,
    dest: Path,
    *,
    library_root: Path | None = None,
    mover: Mover | None = None,
    kind: outputs.OutputKind | str | None = None,
) -> None:
    """挪动 ``source`` 到 ``dest``. ``mover`` 缺省为 ``Path.move``; 回收站等调用方给自己的实现. ``kind`` 是成果种类 (缺省按文件名推断)."""
    do = mover if mover is not None else _path_move
    journal = get_journal()
    tracked = outputs.tracking()
    if not journal.active:
        before = (os.path.lexists(source), os.path.lexists(dest)) if tracked else None
        try:
            do(source, dest)
        except Exception:
            if before is not None:
                _record_half_moved(source, dest, before, library_root, kind)
            raise
        outputs.record_move(source, dest, kind=kind, library_root=library_root)
        return
    seq = journal.begin(JournalOp.MOVE, path=actual_path(source), dest=dest, library_root=library_root)
    before = (os.path.lexists(source), os.path.lexists(dest))
    try:
        do(source, dest)
    except Exception:
        # 两侧的存在状态都没变: 确实没发生. 其余情形 (半成品) 留着意图行, 撤回按磁盘实况处理.
        if (os.path.lexists(source), os.path.lexists(dest)) == before:
            journal.done(seq, ok=False)
        elif tracked:
            _record_half_moved(source, dest, before, library_root, kind, journal_seq=seq)
        raise
    outputs.record_move(source, dest, kind=kind, library_root=library_root, journal_seq=seq)
    journal.done(seq, fingerprint=fingerprint_of(dest))


def _record_half_moved(
    source: Path,
    dest: Path,
    before: tuple[bool, bool],
    library_root: Path | None,
    kind: outputs.OutputKind | str | None,
    *,
    journal_seq: int | None = None,
) -> None:
    """挪动抛了异常: 目标原来没有、现在有了 (例如跨卷复制完、删源失败), 按实况在目标记一行 ``move_in`` 并注明半成功; 其余不记."""
    if before[1] or not os.path.lexists(dest):
        return
    note = "半成功: 源文件仍在" if os.path.lexists(source) else "半成功"
    outputs.record_move(
        source, dest, kind=kind, library_root=library_root, journal_seq=journal_seq, note=note, dest_only=True
    )


@stall.watching
def create(
    path: Path,
    make: Callable[[], object],
    *,
    library_root: Path | None = None,
    kind: outputs.OutputKind | str | None = None,
) -> None:
    """新建 ``path`` (复制 / 硬链 / 符号链接 / 写文件由 ``make`` 完成).

    开启记账时, 目标已存在则先按 ``remove`` 保全, 再新建; 完成后记指纹.
    ``make`` 失败时清理自己留下的半成品 (目标被他人抢先创建的 ``FileExistsError`` 除外), 并把本次保全的原件放回原位,
    失败语义与关闭时一致 (原件原样; 放回时的那条 PRESERVE 撤回时自然是 NOOP).
    成果清单在 ``make`` 成功之后记 (路径上原来有东西记 ``replace``); 关闭记账时 ``make`` 中途失败而留下了新的半成品, 按实况记并注明.
    """
    journal = get_journal()
    tracked = outputs.tracking()
    if not journal.active:
        existed = tracked and os.path.lexists(path)
        try:
            make()
        except Exception:
            if tracked and not existed and os.path.lexists(path):
                outputs.record_write(path, kind=kind, library_root=library_root, note="写入失败后留下的半成品")
            raise
        if tracked:
            outputs.record_write(path, kind=kind, library_root=library_root, existed=existed)
        return
    stored: Path | None = None
    if os.path.lexists(path):
        stored = _remove(path, library_root=library_root, missing_ok=False, tree=False, record=False)
    seq = journal.begin(JournalOp.CREATE, path=path, library_root=library_root)
    try:
        make()
    except FileExistsError:
        journal.done(seq, ok=False)
        raise
    except Exception as exc:
        _discard_partial(path)
        journal.done(seq, ok=False)
        if stored is not None and not _put_back(stored, path):
            raise OriginalNotRestoredError(exc, stored) from exc  # (fork)
        raise
    outputs.record_write(path, kind=kind, library_root=library_root, existed=stored is not None, journal_seq=seq)
    journal.done(seq, fingerprint=fingerprint_of(path))


def prune_undo_dirs(start: Path, undo_root: Path | None) -> None:
    """从存放位置的目录向上删除已空的目录, 到存放处根目录 (含) 为止."""
    if undo_root is None:
        return
    current = start
    while current.name and current != undo_root.parent:
        try:
            current.rmdir()
        except OSError:
            return
        if current.name == UNDO_DIRNAME:
            return
        current = current.parent


class OriginalNotRestoredError(OSError):
    """(fork) 写入失败后原件没能放回原位: 文字里带上原件现在的位置."""

    def __init__(self, cause: BaseException, stored: Path) -> None:
        super().__init__(f"写入失败 ({cause}), 原件没能放回原位, 现在在 {stored}")
        failures.item(
            "original_not_restored",
            stored,
            "有 {n} 个文件写入失败后原件没能放回原位",
            str(self),
            hint="请手动把原件移回, 或用测试模式撤回",
        )


def _put_back(stored: Path, path: Path) -> bool:
    """``create`` 失败后把保全的原件放回 (用存放处记下的真实名字, 不用调用方给的大小写); 放不回 (原位又被占了等)
    也不掩盖原始错误, 原件仍在存放处."""
    try:
        path = path.with_name(stored.name)
        if not os.path.lexists(path):
            raw_move(stored, path)
            prune_undo_dirs(stored.parent, next((p for p in stored.parents if p.name == UNDO_DIRNAME), None))
            return True
    except OSError:
        logger.warning("original left in undo store", stored=str(stored), path=str(path), exc_info=True)
    return False


def _discard_partial(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            return
        path.unlink(missing_ok=True)
    except OSError as exc:
        task_issues.warn("清掉写了一半的文件", path.name, exc)  # (fork)


def remove(
    path: Path,
    *,
    library_root: Path | None = None,
    missing_ok: bool = False,
    batch: RecycleBatch | None = None,
    kind: outputs.OutputKind | str | None = None,
    own_new_file: bool = False,
    name_as: Path | None = None,
) -> Path | None:
    """删除文件或符号链接. 开启记账时挪进存放处, 关闭时挪进回收目录 (``batch`` 缺省取零散删除共用的批次).

    (fork) 关着记账又没给 ``library_root`` 时, 目标是真目录则抛 ``IsADirectoryError``, 什么都不动.
    """
    return _remove(  # (fork) 返回去向
        path,
        library_root=library_root,
        missing_ok=missing_ok,
        tree=False,
        batch=batch,
        kind=kind,
        own_new_file=own_new_file,
        name_as=name_as,
    )


def remove_tree(path: Path, *, library_root: Path, batch: RecycleBatch | None = None) -> Path | None:
    """删除整个目录 (调用方已完成边界检查). 开启记账时整个目录一次改名进存放处, 关闭时一次改名进库内回收目录."""
    return _remove(path, library_root=library_root, missing_ok=False, tree=True, batch=batch)


@stall.watching
def _remove(
    path: Path,
    *,
    library_root: Path | None,
    missing_ok: bool,
    tree: bool,
    batch: RecycleBatch | None = None,
    record: bool = True,
    kind: outputs.OutputKind | str | None = None,
    own_new_file: bool = False,
    name_as: Path | None = None,
) -> Path | None:
    """返回开启记账时原件被挪到的存放位置 (其余情形 None). ``record`` 为假时不记成果清单 (``create`` 内部保全原件, 由它自己记 ``replace``)."""
    if library_root is not None:
        refusal = store_refusal(path, library_root)
        if refusal is not None:
            raise PermissionError(f"拒绝删除 {path}: {refusal}")
    journal = get_journal()
    if not journal.active:
        return _remove_untracked(
            path,
            library_root=library_root,
            missing_ok=missing_ok,
            tree=tree,
            batch=batch,
            record=record,
            kind=kind,
            own_new_file=own_new_file,
            name_as=name_as,
        )
    if not os.path.lexists(path):
        if missing_ok:
            return None
        raise FileNotFoundError(path)
    path = actual_path(path)
    is_dir = path.is_dir() and not path.is_symlink()
    roots: list[Path] = []

    def store(n: int) -> tuple[Path, Path]:
        root, stored_at = undo_store(path, n, library_root)
        roots.append(root)
        return root, stored_at

    seq, stored = journal.begin_preserve(path, library_root=library_root, is_dir=is_dir, store=store)
    try:
        # 存放目录 (按 seq 分的那一级) 独占创建, 撞上残留目录就失败而不是混进去.
        slot = roots[0] / stored.relative_to(roots[0]).parts[0]
        roots[0].mkdir(parents=True, exist_ok=True)
        slot.mkdir()
        stored.parent.mkdir(parents=True, exist_ok=True)
        if is_dir:
            path.rename(stored)
        else:
            raw_move(path, stored)
    except Exception:
        if os.path.lexists(path) and not os.path.lexists(stored):
            journal.done(seq, ok=False)
        raise
    if record:
        outputs.record_remove(
            path, kind=kind, library_root=library_root, to_path=stored, was_dir=is_dir, journal_seq=seq
        )
    journal.done(seq)
    return stored


def _remove_untracked(
    path: Path,
    *,
    library_root: Path | None,
    missing_ok: bool,
    tree: bool,
    batch: RecycleBatch | None,
    record: bool = True,
    kind: outputs.OutputKind | str | None = None,
    own_new_file: bool = False,
    name_as: Path | None = None,
) -> Path | None:
    """测试模式关闭时的删除: 回收目录与存放处之内的是清理 (永久, 记录); 其余一律挪进回收目录 (无库根时用它所在
    目录旁的回收目录). ``own_new_file`` 只给程序自己的文件 (本次任务刚写出、要撤掉的; 数据目录里的缓存): 无库根时直接删.

    返回去向 (挪进回收目录的位置), 其余为 None. 成果清单在磁盘动作成功之后记.
    """
    if not os.path.lexists(path):
        if missing_ok:
            return None
        raise FileNotFoundError(path)
    was_dir = path.is_dir() and not path.is_symlink()
    if library_root is None:
        if tree:
            raise ValueError("整目录删除必须给出库根")
        if was_dir and not is_reparse(path):  # (fork) 目录链接是链接, 照链接删
            raise IsADirectoryError(errno.EISDIR, "这是目录, 整目录删除必须给出库根", str(path))
        if own_new_file or in_store(path, None):
            path.unlink()
            if record:
                outputs.record_remove(path, kind=kind, library_root=None, note="无库根: 直接删除")
            return None
    elif in_store(path, library_root):
        _purge_untracked(path, reason="direct", remover=None, record=False)
        return None
    gone_to = recycle(
        path,
        library_root=library_root,
        batch=batch if batch is not None else default_batch(library_root),
        name_as=name_as,
    )
    if record:
        outputs.record_remove(path, kind=kind, library_root=library_root, to_path=gone_to, was_dir=was_dir)
    return gone_to


@stall.watching
def purge(
    path: Path,
    *,
    library_root: Path,
    reason: str,
    remover: Callable[[Path], None] | None = None,
    record: bool = True,
    on_entry: Callable[[], None] | None = None,
) -> None:
    """永久删除回收目录里的 ``path`` (文件、目录或链接). 清理回收目录的唯一入口.

    ``record`` 为真时往回收目录根追加一条清理记录 (无人值守的自动清理与接口清理用); 用户在回收站面板里手动清空时
    不写文件, 只记日志 (否则「清空」之后目录里又多出一个记录文件).

    测试模式开启时不真删, 挪进存放处 (与其余删除一致). ``remover`` 缺省为递归删除 (不跟随链接);
    调用方需要逐文件统计时自带实现. (fork) ``on_entry``: 删之前数大小时每个文件调一次, 抛异常即停下. ``path`` 不在回收目录或存放处之内一律拒绝 (``ValueError``).
    """
    if not in_store(path, library_root):
        raise ValueError(f"只能清理回收目录或存放处内的内容: {path}")
    refusal = store_refusal(path, library_root)
    if refusal is not None:
        raise ValueError(f"拒绝清理 {path}: {refusal}")
    journal = get_journal()
    if journal.active:
        _remove(path, library_root=library_root, missing_ok=False, tree=path.is_dir() and not path.is_symlink())
        return
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    _purge_untracked(path, reason=reason, remover=remover, record=record, on_entry=on_entry)


def _purge_untracked(
    path: Path,
    *,
    reason: str,
    remover: Callable[[Path], None] | None,
    record: bool,
    on_entry: Callable[[], None] | None = None,
) -> None:
    # 回收目录 / 存放处里的清理不是成果的变化, 不记成果清单 (原路径那行 remove 的 to_path 已指向回收位置).
    size = tree_size(path, on_entry)
    (remover if remover is not None else rmtree_nofollow)(path)
    trash_dir = _store_root(path)
    shown = _relative_to_store(path, trash_dir)
    logger.info("trash purged", path=str(path), size=size, reason=reason)
    if record and trash_dir is not None and trash_dir.name == TRASH_DIRNAME and trash_dir != path:
        append_purge_record(trash_dir, PurgeRecord(path=shown, size=size, time=datetime.now(UTC), reason=reason))


def _store_root(path: Path) -> Path | None:
    """``path`` 所在的最外层保留目录 (回收目录或存放处)."""
    for index, part in enumerate(path.parts):
        if part in (TRASH_DIRNAME, UNDO_DIRNAME):
            return Path(*path.parts[: index + 1])
    return None


def _relative_to_store(path: Path, root: Path | None) -> str:
    if root is None:
        return str(path)
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def rmtree_nofollow(path: Path) -> None:
    """删除文件、链接或目录树; 链接只删链接自身, 树里的任何链接与名称代理目录都不进去.

    (fork) 目标本身或树里有卷挂载点时抛 ``OSError``, 一个也不删 (不悄悄撤掉挂载)."""
    if path.is_symlink():
        path.unlink()
    elif is_name_surrogate_dir(path):
        refuse_volume_mount(path)
        path.rmdir()
    elif path.is_dir():
        if sys.platform == "win32":
            _refuse_nested_mounts(path)
            _remove_tree_nofollow(path)
        else:  # 别处没有名称代理目录; 标准库的实现另防着中途把子目录换成符号链接
            shutil.rmtree(path)
    else:
        path.unlink()


def _remove_tree_nofollow(directory: Path) -> None:
    """(fork) 删一个真目录. 不用 ``shutil.rmtree``: 它只认符号链接与 junction, 别的名称代理目录 (WCI、全局重解析等)
    会被当成普通目录钻进去, 删掉链接目标里的内容. 删的过程中别人先拿走的项跳过 (同 ``shutil.rmtree``).

    每项只 ``lstat`` 一次: 是不是链接和是不是目录由同一次结果判定, 第二次查询出错不会让链接落进递归那一支."""
    with os.scandir(directory) as entries:
        children = [Path(entry.path) for entry in entries]
    for child in children:
        stall.beat()  # (fork, Q425)
        with contextlib.suppress(FileNotFoundError):
            st = child.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                child.unlink()
            elif is_name_surrogate(st):
                refuse_volume_mount(child)
                child.rmdir()
            else:
                _remove_tree_nofollow(child)
    directory.rmdir()


def refuse_volume_mount(path: Path) -> None:
    """(fork) ``path`` (目录链接) 是卷挂载点, 或读不出它指向哪里时抛 ``OSError``."""
    try:
        mounted = is_volume_mount(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(errno.EBUSY, "读不出链接目标, 不删 (分不清是不是卷挂载点)", str(path)) from exc
    if mounted:
        raise OSError(errno.EBUSY, "是卷挂载点, 不删 (删掉会撤掉这个挂载)", str(path))


def _refuse_nested_mounts(directory: Path) -> None:
    """(fork) 不进任何链接地过一遍目录树; 读不了的子目录留给随后的删除去报错."""
    try:
        with os.scandir(directory) as entries:
            children = [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for child in children:
        if is_name_surrogate_dir(child):
            with contextlib.suppress(FileNotFoundError):  # 过一遍的途中被别人拿走了
                refuse_volume_mount(child)
        else:
            _refuse_nested_mounts(child)


def refuse_mounts(path: Path) -> None:
    """(fork, Q553) ``path`` 本身或树里有卷挂载点时抛 ``OSError``; 只读不删."""
    if is_name_surrogate_dir(path):
        refuse_volume_mount(path)
    elif path.is_dir() and not path.is_symlink():
        _refuse_nested_mounts(path)


def preserve_existing(path: Path, *, library_root: Path | None = None) -> bool:
    """原地覆盖写之前: 开启记账且 ``path`` 已存在时把旧文件挪进存放处, 返回是否挪了. 关闭时什么也不做."""
    journal = get_journal()
    if not journal.active or not os.path.lexists(path):
        return False
    remove(path, library_root=library_root)
    return True
