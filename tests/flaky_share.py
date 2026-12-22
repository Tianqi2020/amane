"""把一个本地目录当成网络共享: 断开后, 对它与其下路径的文件系统查询按断网的方式失败."""

import errno
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from amane.utils.path import path_is_under

if sys.platform == "win32":
    DISCONNECT_ERRORS: dict[str, tuple[int, int | None]] = {
        "name_deleted": (errno.EINVAL, 64),  # ERROR_NETNAME_DELETED
        "bad_netpath": (errno.ENOENT, 53),  # ERROR_BAD_NETPATH, errno 与「文件不存在」相同
        "drive_gone": (errno.ENOENT, 3),  # 映射盘断开: ERROR_PATH_NOT_FOUND
    }
else:
    DISCONNECT_ERRORS = {
        "name_deleted": (errno.EIO, None),
        "bad_netpath": (errno.EHOSTDOWN, None),
        "drive_gone": (errno.ENOENT, None),
    }


def disconnect_error(kind: str, path: str) -> OSError:
    code, winerror = DISCONNECT_ERRORS[kind]
    if winerror is None:
        return OSError(code, "share disconnected", path)
    return OSError(code, "share disconnected", path, winerror)


class FlakyShare:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, kind: str = "name_deleted") -> None:
        self.root = str(root)
        self.kind = kind
        self.down = False
        self.queries = 0
        self.unreadable: set[str] = set()
        """库根可达、但读不到的路径 (权限变了、下层挂载掉了)."""
        self._drop_at: int | None = None
        self.down_at: set[int] = set()
        """只有第几次查询 (从 1 起) 断开, 其余正常: 时断时续."""
        for name in ("stat", "lstat", "scandir", "listdir"):
            monkeypatch.setattr(os, name, self._raising(getattr(os, name)))
        for name in ("exists", "lexists", "isdir", "isfile"):
            monkeypatch.setattr(os.path, name, self._swallowing(getattr(os.path, name)))

    def drop_after(self, queries: int) -> None:
        """再放行这么多次查询后断开 (遍历中途断线)."""
        self._drop_at = self.queries + queries

    def disconnect(self) -> None:
        self.down = True

    def reconnect(self) -> None:
        self.down = False
        self._drop_at = None

    def _failure(self, target: Any) -> OSError | None:
        if not isinstance(target, str | os.PathLike):
            return None
        path = os.fspath(target)
        if not isinstance(path, str) or not path_is_under(path, self.root):
            return None
        self.queries += 1
        if self._drop_at is not None and self.queries > self._drop_at:
            self.down = True
        if (
            self.down
            or self.queries in self.down_at
            or any(path_is_under(path, blocked) for blocked in self.unreadable)
        ):
            return disconnect_error(self.kind, path)
        return None

    def _raising(self, original: Callable[..., Any]) -> Callable[..., Any]:
        def call(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            failure = self._failure(path)
            if failure is not None:
                raise failure
            return original(path, *args, **kwargs)

        return call

    def _swallowing(self, original: Callable[..., bool]) -> Callable[..., bool]:
        """``os.path`` 的查询把一切错误当成假, 与真实行为一致."""

        def call(path: Any) -> bool:
            return self._failure(path) is None and original(path)

        return call
