"""(fork) 来源代码与 Surfshark 节点之间的接口: 报告人机验证页, 指定只走原线路. 单独成文件: 来源不能 import 连接节点的模块 (循环导入)."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol


class NodeUse(Protocol):
    """当前任务最近一次经节点发出的请求 (``surfshark_exits.py::NodeLease``)."""

    host: str

    def bar(self, reason: str) -> bool: ...


_original_only: ContextVar[bool] = ContextVar("amane_original_route", default=False)
_last_use: ContextVar[NodeUse | None] = ContextVar("amane_last_node_use", default=None)


@contextmanager
def original_route() -> Generator[None]:
    """块内的请求只走原线路."""
    token = _original_only.set(True)
    try:
        yield
    finally:
        _original_only.reset(token)


def original_only() -> bool:
    return _original_only.get()


def note_node_use(use: NodeUse | None) -> None:
    """记下当前任务最近一次请求用的节点; 走原线路时为空."""
    _last_use.set(use)


def challenged_on_node(host: str) -> bool:
    """来源从正文认出人机验证页时调用: 当前任务刚才对 ``host`` 的请求若经节点发出, 停用该节点并返回真,
    调用方应在 ``original_route`` 里重试一次."""
    use = _last_use.get()
    if use is None or use.host != host:
        return False
    use.bar("challenge_page")
    return True
