"""(fork) 翻译后端是否可用: 会话级的一道闸, 由 ``service_guard`` 看守.

翻译请求遇到「连不上」或「404 模型不存在」时, 这类失败不会因为立刻重试而变好, 要等条件满足 (服务起来了、模型出现在服务的模型列表里).
闸记下当前缺的条件 (``Pause``); 闸合着时翻译器不再发请求 (直接记同一个失败), 自动重译与纯翻译任务留在队列里不跑 (不丢、不白跑),
看守发现条件满足后开闸, 一切自动恢复.

只有看守挂上之后 (``supervised``) 闸才生效: 没有看守 (测试、远程翻译服务管不了) 时翻译器仍按原来的时间冷却处理.
闸是进程内的会话级状态, 与译文缓存、并发合并同一性质; 配置热重载重建翻译器时不丢.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from ..enums import TaskType

__all__ = ["Pause", "TranslationGate", "translation_gate"]


class Pause(StrEnum):
    SERVICE_DOWN = "service_down"
    """翻译服务连不上 (没起 / 端口没响应)."""
    MODEL_MISSING = "model_missing"
    """服务在跑, 但配置的模型不在它的模型列表 (``/api/tags``) 里."""


HELD_TASK_TYPES = frozenset({TaskType.ACTOR_OVERVIEW_TRANSLATE, TaskType.TAG_TRANSLATE_LEFTOVER})
"""闸合着时不认领的任务类型: 只做翻译的任务, 留在队列里等条件满足 (别的任务里的翻译失败照旧保留原文、由自动重译补)."""


class TranslationGate:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._reason: Pause | None = None
        self._since: float | None = None
        self._supervised = False
        self._listeners: list[Callable[[], None]] = []

    @property
    def supervised(self) -> bool:
        return self._supervised

    @supervised.setter
    def supervised(self, value: bool) -> None:
        self._supervised = value

    @property
    def reason(self) -> Pause | None:
        """闸合着时缺的条件; 开着或没有看守时为 ``None``."""
        return self._reason if self._supervised else None

    @property
    def since(self) -> float | None:
        """合上的时刻 (unix 秒); 开着为 ``None``."""
        return self._since if self.reason is not None else None

    def add_listener(self, callback: Callable[[], None]) -> None:
        """闸新合上 (或缺的条件变了) 时调用, 看守据此醒来."""
        self._listeners.append(callback)

    def report(self, reason: Pause) -> None:
        """翻译器遇到一次「连不上 / 模型不存在」: 记下缺的条件. 没有看守时什么也不做 (保持原来的时间冷却)."""
        if not self._supervised:
            return
        self.set(reason)

    def set(self, reason: Pause) -> None:
        changed = reason is not self._reason
        if self._reason is None:
            self._since = self._clock()
        self._reason = reason
        if changed:
            for callback in list(self._listeners):
                callback()

    def clear(self) -> bool:
        """开闸; 原来是合着的返回 True."""
        was = self._reason is not None
        self._reason, self._since = None, None
        return was

    def held_task_types(self) -> frozenset[TaskType]:
        return HELD_TASK_TYPES if self.reason is not None else frozenset()


_GATE = TranslationGate()


def translation_gate() -> TranslationGate:
    return _GATE
