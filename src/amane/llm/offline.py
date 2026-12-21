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

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime

from .shared_slots import PaceKey, SharedModelSlots, SlotKind, hold

__all__ = [
    "ModelCallSkipped",
    "OfflineGate",
    "ask_once",
    "blocking",
    "check",
    "cli_timeout",
    "current_gate",
    "offline_gate",
    "publish_cli_cooldown",
    "shared_cli_cooldown",
    "shared_slot",
]


class ModelCallSkipped(Exception):
    """闸门不允许调用模型: 这一步没有发出请求 (调用点收住它, 当作没有答复)."""


@dataclass
class OfflineGate:
    allow_calls: bool = False
    """为真时照常调用模型 (重算任务的「允许调模型」); 默认不允许."""
    needs_model: list[str] = field(default_factory=list)
    """被闸门拦下的步骤, 形如 ``translate:title`` / ``adjudicate:plot,title`` / ``genre_judge``; 去重保序."""
    slots: SharedModelSlots | None = None
    """(fork) 重算子进程里跨进程共用的模型并发名额 (``shared_slots``); 本进程重算与普通刮削为 None."""
    cli_timeout: float | None = None
    """(fork) 本机 CLI 单次调用的时限 (秒), 比客户端自己的时限短时用它; None = 用客户端的."""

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


@asynccontextmanager
async def shared_slot(kind: SlotKind, pace: PaceKey | None = None, interval: float = 0.0) -> AsyncGenerator[None]:
    """(fork) 发模型请求时包在外面: 当前闸门带跨进程状态 (重算子进程) 时先拿一个名额, 再按 ``pace`` 客户端的间隔
    (它进程内限速器的 ``time_period``) 与其它子进程错开发起; 否则什么也不做."""
    gate = _GATE.get()
    if gate is None or gate.slots is None:
        yield
        return
    async with hold(gate.slots.of(kind)):
        if pace is not None:
            await gate.slots.pace(pace, interval)
        yield


@asynccontextmanager
async def ask_once(key: str) -> AsyncGenerator[None]:
    """(fork) 只该问一次的请求 (先查留存、没有才问) 包在外面: 同一个键在重算子进程之间排队, 免得几个子进程同时没查到、各问一次;
    其它路径什么也不做 (进程内的排队由调用方自己的锁管)."""
    gate = _GATE.get()
    if gate is None or gate.slots is None:
        yield
        return
    async with hold(gate.slots.once_lock(key)):
        yield


def shared_cli_cooldown() -> datetime | None:
    """(fork) 别的重算子进程登记的 CLI 额度冷却结束时刻; 不在重算子进程里或没有时为 None."""
    gate = _GATE.get()
    return gate.slots.cooldown_until() if gate is not None and gate.slots is not None else None


def publish_cli_cooldown(until: datetime) -> None:
    """(fork) 撞上 CLI 额度时登记给其它重算子进程; 不在重算子进程里时什么也不做."""
    gate = _GATE.get()
    if gate is not None and gate.slots is not None:
        gate.slots.publish_cooldown(until)


def cli_timeout(default: float) -> float:
    """(fork) 本机 CLI 这次调用的时限: 闸门给了更短的时限就用它."""
    gate = _GATE.get()
    if gate is None or gate.cli_timeout is None:
        return default
    return min(default, gate.cli_timeout)
