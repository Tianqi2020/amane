"""媒体库路径上的写盘原语. 测试模式关闭时直通原操作; 开启时先记账再动磁盘, 且从不真删文件.

所有作用于媒体库路径的写盘 (整理、写 NFO / 图片 / 链接、删除、回收站) 都经这里, 以便撤回:

- ``move`` 记 (原路径, 新路径).
- ``create`` 只在目标原本不存在时使用, 记指纹; 撤回只删指纹一致的产物.
- ``remove`` / ``remove_tree`` 不删, 挪进存放处 (``.amane_undo``) 并记下位置.
- ``mkdir`` 逐级记下本次新建的目录; ``rmdir`` 记下被剪掉的目录.

存放处: 目标在 ``library_root`` 内 → ``{库根}/.amane_undo/{seq}/{相对库根的路径}``;
否则 (链接树等) → ``{目标所在目录}/.amane_undo/{seq}/{文件名}``. 按 seq 分目录以避免重名.

撤回的实现见 ``undo.py``, 账本格式见 ``journal.py``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from .journal import JournalOp, fingerprint_of, get_journal
from .rules import UNDO_DIRNAME

type Mover = Callable[[Path, Path], None]


def raw_move(source: Path, dest: Path) -> None:
    """不记账的挪动: 同盘改名, 跨设备时回退为复制再删源 (目录用 ``shutil.move``)."""
    try:
        source.rename(dest)
    except OSError:
        if source.is_dir() and not source.is_symlink():
            shutil.move(source, dest)
            return
        # 文件: 独占创建目标, 目标已存在时失败而不是覆盖.
        try:
            with source.open("rb") as reader, dest.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
        except FileExistsError:
            raise
        except OSError:
            dest.unlink(missing_ok=True)
            raise
        shutil.copystat(source, dest)
        source.unlink()


def _path_move(source: Path, dest: Path) -> None:
    source.move(dest)


def rename(source: Path, dest: Path) -> None:
    """``Path.rename``, 供 ``move(mover=...)`` 使用: 同盘改名, 目标已存在时按平台报错."""
    source.rename(dest)


def undo_store(path: Path, seq: int, library_root: Path | None) -> tuple[Path, Path]:
    """返回 (存放处根目录, 条目的存放位置)."""
    if library_root is not None:
        try:
            relative = path.relative_to(library_root)
        except ValueError:
            pass
        else:
            root = library_root / UNDO_DIRNAME
            return root, root / str(seq) / relative
    root = path.parent / UNDO_DIRNAME
    return root, root / str(seq) / path.name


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


def move(
    source: Path,
    dest: Path,
    *,
    library_root: Path | None = None,
    mover: Mover | None = None,
) -> None:
    """挪动 ``source`` 到 ``dest``. ``mover`` 缺省为 ``Path.move``; 回收站等调用方给自己的实现."""
    do = mover if mover is not None else _path_move
    journal = get_journal()
    if not journal.active:
        do(source, dest)
        return
    seq = journal.begin(JournalOp.MOVE, path=source, dest=dest, library_root=library_root)
    before = (os.path.lexists(source), os.path.lexists(dest))
    try:
        do(source, dest)
    except Exception:
        # 两侧的存在状态都没变: 确实没发生. 其余情形 (半成品) 留着意图行, 撤回按磁盘实况处理.
        if (os.path.lexists(source), os.path.lexists(dest)) == before:
            journal.done(seq, ok=False)
        raise
    journal.done(seq, fingerprint=fingerprint_of(dest))


def create(path: Path, make: Callable[[], object], *, library_root: Path | None = None) -> None:
    """新建 ``path`` (复制 / 硬链 / 符号链接 / 写文件由 ``make`` 完成).

    开启记账时, 目标已存在则先按 ``remove`` 保全, 再新建; 完成后记指纹.
    ``make`` 失败时清理自己留下的半成品 (目标被他人抢先创建的 ``FileExistsError`` 除外).
    """
    journal = get_journal()
    if not journal.active:
        make()
        return
    if os.path.lexists(path):
        remove(path, library_root=library_root)
    seq = journal.begin(JournalOp.CREATE, path=path, library_root=library_root)
    try:
        make()
    except FileExistsError:
        journal.done(seq, ok=False)
        raise
    except Exception:
        _discard_partial(path)
        journal.done(seq, ok=False)
        raise
    journal.done(seq, fingerprint=fingerprint_of(path))


def _discard_partial(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            return
        path.unlink(missing_ok=True)
    except OSError:
        pass


def remove(path: Path, *, library_root: Path | None = None, missing_ok: bool = False) -> None:
    """删除文件或符号链接. 开启记账时挪进存放处."""
    _remove(path, library_root=library_root, missing_ok=missing_ok, tree=False)


def remove_tree(path: Path, *, library_root: Path | None = None) -> None:
    """删除整个目录 (调用方已完成边界检查). 开启记账时整个目录一次改名进存放处."""
    _remove(path, library_root=library_root, missing_ok=False, tree=True)


def _remove(path: Path, *, library_root: Path | None, missing_ok: bool, tree: bool) -> None:
    journal = get_journal()
    if not journal.active:
        if tree:
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=missing_ok)
        return
    if not os.path.lexists(path):
        if missing_ok:
            return
        raise FileNotFoundError(path)
    is_dir = path.is_dir() and not path.is_symlink()
    seq, stored = journal.begin_preserve(
        path,
        library_root=library_root,
        is_dir=is_dir,
        store=lambda n: undo_store(path, n, library_root),
    )
    try:
        stored.parent.mkdir(parents=True, exist_ok=True)
        if is_dir:
            path.rename(stored)
        else:
            raw_move(path, stored)
    except Exception:
        if os.path.lexists(path) and not os.path.lexists(stored):
            journal.done(seq, ok=False)
        raise
    journal.done(seq)


def preserve_existing(path: Path, *, library_root: Path | None = None) -> bool:
    """原地覆盖写之前: 开启记账且 ``path`` 已存在时把旧文件挪进存放处, 返回是否挪了. 关闭时什么也不做."""
    journal = get_journal()
    if not journal.active or not os.path.lexists(path):
        return False
    remove(path, library_root=library_root)
    return True
