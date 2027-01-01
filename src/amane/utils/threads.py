"""同步函数进入默认线程池, 供事件循环 ``await``. 已在工作线程里用 ``.sync``, 不要再进一次线程池."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial, update_wrapper
from pathlib import Path
from typing import Any

from ..concurrency.stall import look, look_long
from .path import existing_disk_path as _existing_disk_path


class in_thread[**P, R]:
    """``await fn(...)`` 进入线程池, ``fn.sync(...)`` 原地执行."""

    __slots__ = ("__dict__", "__wrapped__", "sync")

    def __init__(self, fn: Callable[P, R]) -> None:
        self.sync = fn
        update_wrapper(self, fn)

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]:
        return asyncio.to_thread(self.sync, *args, **kwargs)


class read_in_thread[**P, R](in_thread[P, R]):
    """(fork, Q425) 只读查询用的 ``in_thread``: 第一个参数是查的路径, 盘没有响应时放下不等, 抛 ``Stalled``."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]:
        path = args[0]
        assert isinstance(path, Path)
        return look(partial(self.sync, *args, **kwargs), path=path)


class walk_in_thread[**P, R](in_thread[P, R]):
    """(fork, Q425) 遍历类查询: 第一个参数是遍历的目录; ``sync`` 里每一项调 ``stall.beat``, 按有没有进展算超时."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]:
        path = args[0]
        assert isinstance(path, Path)
        return look_long(partial(self.sync, *args, **kwargs), path=path)


@read_in_thread
def existing_disk_path(path: Path, *, follow_symlinks: bool = True) -> Path | None:
    """先试传入路径, 不存在再试规范等价的 NFC / NFD."""
    return _existing_disk_path(path, follow_symlinks=follow_symlinks)


@read_in_thread
def path_exists(path: Path, *, follow_symlinks: bool = True) -> bool:
    return _existing_disk_path(path, follow_symlinks=follow_symlinks) is not None


@read_in_thread
def path_is_dir(path: Path) -> bool:
    return path.is_dir()
