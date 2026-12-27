"""(fork) 任务记录的设置快照 (``config.hot.json``): 内容相同的只存一份.

共用副本在 ``{log_dir}/tasks/config/{编号}.json``, 编号 = 内容 (``\\n`` 换行的 UTF-8) 的 sha256 前 16 位;
任务目录的 ``task.json`` 用 ``config_hot`` 记编号. 旧任务与导出包仍是任务目录里自带的 ``config.hot.json``, 读取时它优先.
旧副本的转换 (``convert``) 与没人引用的共用副本的清理 (``sweep``) 由 ``app/trash_janitor.py`` 与数据管理页的清除调用.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .log_retention import RECENT_GUARD_SECONDS

if TYPE_CHECKING:
    from collections.abc import Collection

CONFIG_DIRNAME = "config"
TASK_CONFIG_FILENAME = "config.hot.json"
_ID = re.compile(r"[0-9a-f]{16}")
_COPY = re.compile(r"([0-9a-f]{16})\.json")
_TEMP = re.compile(r"[0-9a-f]{16}\.json\.tmp")
_TASK_DIR = re.compile(r"task-(\d+)")

_lock = threading.Lock()
"""写入与删除共用副本互斥: 刚要用的副本不会同时被清掉."""


@dataclass
class ConvertOutcome:
    task_ids: list[int] = field(default_factory=list)
    """转换过 (或改到一半) 的任务号."""
    converted: int = 0
    bytes: int = 0
    """删掉的旧副本字节数."""
    errors: int = 0


@dataclass
class SweepOutcome:
    removed: int = 0
    freed: int = 0
    errors: list[str] = field(default_factory=list)
    remaining: int = 0
    """清理后还在的共用副本数."""
    settled: bool = True
    """每一份都查过了引用: 没有因为刚用过、``task.json`` 读不出或删除失败而留到下一轮的."""


def _normalize(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _copy_path(tasks_dir: Path, ident: str) -> Path:
    return tasks_dir / CONFIG_DIRNAME / f"{ident}.json"


def store(tasks_dir: Path, data: bytes) -> str:
    """存一份共用副本, 返回编号; 已有的只更新修改时间. 写不进去抛 ``OSError``."""
    data = _normalize(data)
    ident = hashlib.sha256(data).hexdigest()[:16]
    path = _copy_path(tasks_dir, ident)
    with _lock:
        try:
            os.utime(path)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(f"{path.name}.tmp")
            temp.write_bytes(data)
            temp.replace(path)
    return ident


def _load_snapshot(path: Path) -> dict[str, Any]:
    """读 ``task.json``; 读不出或不是 JSON 对象抛 ``OSError`` / ``ValueError``."""
    snapshot = json.loads(path.read_bytes())
    if not isinstance(snapshot, dict):
        raise ValueError(f"不是 JSON 对象: {path}")
    return snapshot


def _reference(snapshot: dict[str, Any]) -> str | None:
    ident = snapshot.get("config_hot")
    return ident if isinstance(ident, str) and _ID.fullmatch(ident) else None


def read(root: Path) -> str:
    """任务目录 ``root`` 的设置快照; 目录里和共用副本都没有时抛 ``FileNotFoundError``."""
    own = root / TASK_CONFIG_FILENAME
    if own.is_file():
        return own.read_text(encoding="utf-8")
    try:
        ident = _reference(_load_snapshot(root / "task.json"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(f"没有设置快照: {root}") from exc
    if ident is None:
        raise FileNotFoundError(f"没有设置快照: {root}")
    return _copy_path(root.parent, ident).read_text(encoding="utf-8")


def _subdirs(tasks_dir: Path) -> list[os.DirEntry[str]]:
    with os.scandir(tasks_dir) as entries:
        return [entry for entry in entries if entry.name != CONFIG_DIRNAME and entry.is_dir()]


def _convert_one(tasks_dir: Path, root: Path, cutoff: float) -> int | None:
    """把一个任务目录里的旧副本换成编号, 返回删掉的字节数; 不该动的返回 None, 出错抛异常."""
    own = root / TASK_CONFIG_FILENAME
    task_json = root / "task.json"
    try:
        own_stat = own.lstat()
        task_stat = task_json.lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISREG(own_stat.st_mode) and stat.S_ISREG(task_stat.st_mode)):
        return None
    if max(own_stat.st_mtime, task_stat.st_mtime) >= cutoff:
        return None
    snapshot = _load_snapshot(task_json)
    known = _reference(snapshot)
    if known is not None and _copy_path(tasks_dir, known).is_file():
        # 已记了编号还留着旧副本 (上次没删掉): 以编号为准, 不能用它改回去
        own.unlink()
        return own_stat.st_size
    data = _normalize(own.read_bytes())
    ident = store(tasks_dir, data)
    if _copy_path(tasks_dir, ident).read_bytes() != data:
        raise OSError(f"共用副本内容对不上: {ident}")
    snapshot["config_hot"] = ident
    temp = root / "task.json.tmp"
    try:
        temp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # 日志保留按最新文件的修改时间判断新旧: 不能因为转换让旧日志变新.
        os.utime(temp, ns=(task_stat.st_atime_ns, task_stat.st_mtime_ns))
        if task_json.lstat().st_mtime_ns != task_stat.st_mtime_ns:
            return None  # 这期间任务重新开始写了
        temp.replace(task_json)
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
    own.unlink()
    return own_stat.st_size


def convert(tasks_dir: Path, active_task_ids: Collection[int]) -> ConvertOutcome:
    """已结束任务目录里的旧 ``config.hot.json`` 转成共用副本 (同步, 调用方放进线程). 出错的目录原样留着."""
    outcome = ConvertOutcome()
    cutoff = time.time() - RECENT_GUARD_SECONDS
    try:
        entries = _subdirs(tasks_dir)
    except FileNotFoundError:
        return outcome
    except OSError:
        outcome.errors += 1
        return outcome
    for entry in entries:
        match = _TASK_DIR.fullmatch(entry.name)
        if match is None or entry.is_symlink() or entry.is_junction():
            continue
        task_id = int(match.group(1))
        if task_id in active_task_ids:
            continue
        try:
            size = _convert_one(tasks_dir, Path(entry.path), cutoff)
        except OSError, ValueError:
            outcome.errors += 1
            outcome.task_ids.append(task_id)
            continue
        if size is None:
            continue
        outcome.task_ids.append(task_id)
        outcome.converted += 1
        outcome.bytes += size
    return outcome


def _files(tasks_dir: Path) -> list[tuple[str, Path, os.stat_result]]:
    """共用副本目录里的普通文件; 目录不存在或读不开为空."""
    found: list[tuple[str, Path, os.stat_result]] = []
    try:
        with os.scandir(tasks_dir / CONFIG_DIRNAME) as entries:
            for entry in entries:
                with suppress(OSError):
                    if entry.is_file(follow_symlinks=False):
                        found.append((entry.name, Path(entry.path), entry.stat(follow_symlinks=False)))
    except OSError:
        return []
    return found


def count(tasks_dir: Path) -> int:
    return sum(1 for name, _, _ in _files(tasks_dir) if _COPY.fullmatch(name))


def usage(tasks_dir: Path) -> tuple[int, int]:
    """共用副本目录的 (字节数, 文件数)."""
    files = _files(tasks_dir)
    return sum(st.st_size for _, _, st in files), len(files)


def _drop_referenced(tasks_dir: Path, unused: dict[str, Path]) -> None:
    """从 ``unused`` 里去掉有任务引用的; 有 ``task.json`` 读不出时抛异常."""
    for entry in _subdirs(tasks_dir):
        if not unused:
            return
        try:
            snapshot = _load_snapshot(Path(entry.path) / "task.json")
        except FileNotFoundError:
            continue
        ident = _reference(snapshot)
        if ident is not None:
            unused.pop(ident, None)


def _remove_older(path: Path, cutoff: float, outcome: SweepOutcome) -> bool:
    with _lock:
        try:
            st = path.lstat()
            if st.st_mtime >= cutoff:
                outcome.settled = False
                return False
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            outcome.errors.append(f"{path.name}: {exc}")
            outcome.settled = False
            return False
    outcome.removed += 1
    outcome.freed += st.st_size
    return True


def sweep(tasks_dir: Path, *, min_age: float = RECENT_GUARD_SECONDS) -> SweepOutcome:
    """删掉没有任务引用、且 ``min_age`` 秒内没用过的共用副本, 以及残留的临时文件 (同步, 调用方放进线程).

    有任何 ``task.json`` 读不出 (不存在除外) 时不删副本: 宁可多留.
    """
    outcome = SweepOutcome()
    now = time.time()
    unused: dict[str, Path] = {}
    for name, path, st in _files(tasks_dir):
        if match := _COPY.fullmatch(name):
            outcome.remaining += 1
            if st.st_mtime < now - min_age:
                unused[match.group(1)] = path
            else:
                outcome.settled = False
        elif _TEMP.fullmatch(name) and st.st_mtime < now - RECENT_GUARD_SECONDS:
            _remove_older(path, now - RECENT_GUARD_SECONDS, outcome)
    if not unused:
        return outcome
    try:
        _drop_referenced(tasks_dir, unused)
    except (OSError, ValueError) as exc:
        outcome.errors.append(f"task.json: {exc}")
        outcome.settled = False
        return outcome
    for path in unused.values():
        if _remove_older(path, now - min_age, outcome):
            outcome.remaining -= 1
    return outcome
