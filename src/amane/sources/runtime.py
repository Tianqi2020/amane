"""进程级的第一层入口: 当前的 ``SourcesStore`` (照 ``lineage.runtime`` 的做法). 没设置 (例如单元测试) 时什么也不写."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import SourcesStore

_store: SourcesStore | None = None


def set_store(store: SourcesStore | None) -> None:
    """(fork) ``global``: 进程级唯一入口, 启动时设置."""
    global _store
    _store = store


def get_store() -> SourcesStore | None:
    return _store
