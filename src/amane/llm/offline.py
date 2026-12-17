"""模型闸门: 离线重算 (``RECOMPUTE``) 里不允许发出任何模型请求, 需要模型的步骤只记下「需要模型」.

用法: 重算任务用 ``offline_gate(OfflineGate(allow_calls=False))`` 把整次刮削管线包起来; 管线里每个真正要发模型请求的地方
(API 调用、本机 Claude CLI) 在发出之前先调 ``check(label)``:

- 没有闸门 (普通刮削等所有其它路径), 或闸门允许调用: ``check`` 什么也不做, 行为与没有这个模块时完全一样;
- 闸门不允许调用: 把 ``label`` 记进 ``gate.needs_model`` 并抛 ``ModelCallSkipped``. 抛出由各调用点的漏斗收住, 当作「这一步没有拿到答复」
  (翻译返回 ``None``, 裁决返回失败的答复), 不当作模型故障, 也不记翻译失败.

留存的答复 (译文缓存、裁决留存) 在发请求之前就被复用, 不经过 ``check``, 所以「输入和提示词没变就沿用」不算需要模型.

合同测试 (``tests/llm/test_offline_gate_contract.py``) 用 AST 扫 ``src/amane``: 每个调用 ``model_request(`` 或本机 CLI 客户端 ``ask`` / ``ask_answer`` 的函数,
都必须在这些调用之前先调 ``check``; 新增一个模型调用点而没接闸门, CI 就不过.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

__all__ = [
    "ModelCallSkipped",
    "OfflineGate",
    "blocking",
    "check",
    "current_gate",
    "offline_gate",
]


class ModelCallSkipped(Exception):
    """闸门不允许调用模型: 这一步没有发出请求 (调用点收住它, 当作没有答复)."""


@dataclass
class OfflineGate:
    allow_calls: bool = False
    """为真时照常调用模型 (重算任务的「允许调模型」); 默认不允许."""
    needs_model: list[str] = field(default_factory=list)
    """被闸门拦下的步骤, 形如 ``translate:title`` / ``adjudicate:plot,title`` / ``genre_judge``; 去重保序."""

    def note(self, label: str) -> None:
        if label not in self.needs_model:
            self.needs_model.append(label)


_GATE: ContextVar[OfflineGate | None] = ContextVar("offline_gate", default=None)


@contextmanager
def offline_gate(gate: OfflineGate) -> Generator[OfflineGate]:
    token = _GATE.set(gate)
    try:
        yield gate
    finally:
        _GATE.reset(token)


def current_gate() -> OfflineGate | None:
    return _GATE.get()


def blocking() -> bool:
    """当前上下文有闸门且不允许调用模型."""
    gate = _GATE.get()
    return gate is not None and not gate.allow_calls


def check(label: str) -> None:
    """发模型请求之前调用: 闸门不允许时记下 ``label`` 并抛 ``ModelCallSkipped``."""
    gate = _GATE.get()
    if gate is None or gate.allow_calls:
        return
    gate.note(label)
    raise ModelCallSkipped(label)
