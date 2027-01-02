"""(fork) 数据目录的单实例锁: 同一个数据目录同时只许一个进程跑.

用操作系统的文件锁 (``<data_dir>/.amane.lock``), 进程退出或崩溃时系统自动放掉, 锁文件本身留着没有含义.
同一进程内可重复取 (按次计数), 只挡别的进程.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

LOCK_NAME = ".amane.lock"
_RETRY_SECONDS = 2.0
_RETRY_STEP = 0.2
"""上一个进程刚退出时系统放锁可能稍晚 (托盘重启会马上起新的), 拿不到先隔一下再试."""

_held: dict[str, list[int]] = {}  # 规范化的锁文件路径 -> [文件描述符, 持有次数]
_guard = threading.Lock()


class DataDirInUse(RuntimeError):
    pass


def _lock(fd: int) -> None:
    """拿不到时抛 ``OSError``, 不等."""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # 从当前位置 (0) 起锁 1 字节
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class InstanceLock:
    def __init__(self, key: str) -> None:
        self._key: str | None = key

    def release(self) -> None:
        """重复调用无害."""
        with _guard:
            key, self._key = self._key, None
            if key is None:
                return
            entry = _held[key]
            entry[1] -= 1
            if not entry[1]:
                os.close(entry[0])  # 关闭即解锁
                del _held[key]


def acquire(data_dir: Path) -> InstanceLock:
    """别的进程占着时抛 ``DataDirInUse``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir.resolve() / LOCK_NAME
    key = os.path.normcase(path)
    with _guard:
        if entry := _held.get(key):
            entry[1] += 1
            return InstanceLock(key)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + _RETRY_SECONDS
        while True:
            try:
                _lock(fd)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise DataDirInUse(f"数据目录 {data_dir.resolve()} 已有另一个 Amane 实例在用, 本实例退出") from exc
                time.sleep(_RETRY_STEP)
        _held[key] = [fd, 1]
    return InstanceLock(key)
