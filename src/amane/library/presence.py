"""(fork) 区分「文件不在了」与「读不到」: 按磁盘状态删库内记录之前的核对.

网络盘断开时 ``Path.exists`` 返回假, 与文件被删没有区别; Windows 上断网的错误码 53 / 67 还映射成 ``ENOENT``.
据此删行会把整个库的记录清空, 因此所有按「磁盘上没有」删 ``media_files`` 行的路径都先经 ``confirm_missing``.
"""

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from stat import S_ISDIR

import structlog

from ..concurrency import stall  # (fork, Q425)
from ..concurrency.detached import Stalled
from ..concurrency.stall import look_long
from ..utils.path import path_forms
from ..utils.threads import in_thread

_WIN_NOT_FOUND = frozenset({2, 3})
"""``ERROR_FILE_NOT_FOUND`` / ``ERROR_PATH_NOT_FOUND``. 同样映射成 ``ENOENT`` 的 53 (找不到网络路径)、67 (找不到网络名) 等不算."""

logger = structlog.get_logger()


class Presence(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"
    """读不到 (断网、权限、设备错误), 不能当作不存在."""


class RootState(StrEnum):
    READABLE = "readable"
    EMPTY = "empty"
    """可读但没有任何内容. 挂载点未挂载时是这个样子, 与库被清空无法区分."""
    UNREACHABLE = "unreachable"


@dataclass(frozen=True, slots=True)
class PresenceReport[K]:
    root: RootState
    present: list[K]
    absent: list[K]
    unknown: list[K]


def _means_absent(exc: OSError) -> bool:
    if isinstance(exc, NotADirectoryError):
        return True
    if not isinstance(exc, FileNotFoundError):
        return False
    return sys.platform != "win32" or exc.winerror in _WIN_NOT_FOUND


def probe_path(path: str | Path) -> Presence:
    """``path`` 上有没有文件 (占着同一名字的目录不算), 不跟随符号链接.

    只说明这一次查询的结果; 映射盘断开时也报「不存在」, 须与 ``probe_root`` 配合.
    """
    for candidate in path_forms(path):
        try:
            found = os.lstat(candidate)
        except OSError as exc:
            if not _means_absent(exc):
                return Presence.UNKNOWN
        else:
            if not S_ISDIR(found.st_mode):
                return Presence.PRESENT
    return Presence.ABSENT


def probe_root(root: str | Path) -> RootState:
    try:
        with os.scandir(root) as entries:
            return RootState.EMPTY if next(entries, None) is None else RootState.READABLE
    except OSError:
        return RootState.UNREACHABLE


def _confirm_missing[K](paths: Mapping[K, str], root: str) -> PresenceReport[K]:
    """核对 ``root`` 下的一批路径.

    「不在」须满足: 查询前后库根都可读, 且两次查询都不在. 库根中途不可达时停止查询 (断网时每次查询都可能等到超时),
    除已确认存在的以外一律记为 ``unknown``.

    空库根 (``root`` 为 ``EMPTY``) 也算可读, 但挂载点没挂上时同样是空的: 要据 ``absent`` 删记录的调用方须同时看 ``root``.
    """
    present: list[K] = []
    absent: list[K] = []
    unknown: list[K] = []

    def unreachable() -> PresenceReport[K]:
        seen = set(present)
        return PresenceReport(RootState.UNREACHABLE, present, [], [key for key in paths if key not in seen])

    if probe_root(root) is RootState.UNREACHABLE:
        return unreachable()
    for key, path in paths.items():
        stall.beat()  # (fork, Q425)
        match probe_path(path):
            case Presence.PRESENT:
                present.append(key)
            case Presence.ABSENT:
                absent.append(key)
            case Presence.UNKNOWN:
                if probe_root(root) is RootState.UNREACHABLE:
                    return unreachable()
                unknown.append(key)
    state = probe_root(root)
    if state is RootState.UNREACHABLE:
        return unreachable()
    if not absent:
        return PresenceReport(state, present, absent, unknown)
    confirmed: list[K] = []
    for key in absent:
        match probe_path(paths[key]):
            case Presence.PRESENT:
                present.append(key)
            case Presence.ABSENT:
                confirmed.append(key)
            case Presence.UNKNOWN:
                unknown.append(key)
    state = probe_root(root)
    if state is RootState.UNREACHABLE:
        return unreachable()
    return PresenceReport(state, present, confirmed, unknown)


class _ConfirmMissing(in_thread):
    """(fork, Q425) ``confirm_missing``: 盘没有响应时放下不等, 按库根读不到算 (一条都不算「不在」)."""

    async def __call__[K](self, paths: Mapping[K, str], root: str) -> PresenceReport[K]:
        try:
            return await look_long(partial(self.sync, paths, root), path=Path(root))
        except Stalled:
            logger.warning("presence check stalled, treated as unreachable", root=root)
            return PresenceReport(RootState.UNREACHABLE, [], [], list(paths))


confirm_missing = _ConfirmMissing(_confirm_missing)
