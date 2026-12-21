"""(fork) 离线重算子进程的日志转回父进程: 子进程照常用 structlog 记日志, 记录经跨进程队列交给父进程, 由父进程的处理器写进 app.log.

几个进程各自写同一个 app.log 会在轮转时互相冲突, 只交给父进程写就没有这个问题, 翻译与裁决的明细也和本进程重算一样留在 app.log 里.
子进程记录时已跑过 ``SHARED_PROCESSORS`` (时间戳、级别、上下文), 父进程按原样渲染; 子进程的上下文另带上父进程起子进程时的上下文 (如 task_id)
与 ``worker_pid``, 便于按任务、按子进程区分. 父进程接收线程里没有事件循环, 子进程的记录不转发到界面的实时日志 (WebSocket).
"""

from __future__ import annotations

import logging
import multiprocessing
import os
from dataclasses import dataclass, field
from logging.handlers import QueueListener
from multiprocessing.queues import Queue
from typing import Any

import structlog

from .logging import setup_logging

__all__ = ["LogChannel", "forward_logs", "open_channel"]

_PLAIN = (str, int, float, bool, type(None))


@dataclass(frozen=True, slots=True)
class LogChannel:
    """随启动参数交给子进程 (队列不能经管道发送)."""

    queue: Queue[logging.LogRecord]
    level: int
    context: dict[str, Any] = field(default_factory=dict)


def _plain(value: Any) -> Any:
    if isinstance(value, _PLAIN):
        return value
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return str(value)


class _Forward(logging.Handler):
    """子进程端: 把记录改成能 pickle 的样子放进队列 (structlog 的事件字典保留成字典, 父进程按 structlog 记录渲染)."""

    def __init__(self, queue: Queue[logging.LogRecord], context: dict[str, Any]) -> None:
        super().__init__()
        self._queue = queue
        self._context = context

    def emit(self, record: logging.LogRecord) -> None:
        try:
            out = logging.makeLogRecord(record.__dict__)
            if isinstance(record.msg, dict):
                out.msg = _plain(record.msg)
                out.__dict__["_logger"] = logging.getLogger(
                    record.name
                )  # 父进程的 ProcessorFormatter 靠它认出 structlog 记录
            else:
                text = record.getMessage()
                if record.exc_info:
                    text += "\n" + logging.Formatter().formatException(record.exc_info)
                out.msg = text
                out.__dict__.update(self._context)  # 父进程的 ExtraAdder 会把它们加进记录
            out.args = ()
            out.exc_info = None
            out.exc_text = None
            out.stack_info = None
            self._queue.put_nowait(out)
        except Exception:
            self.handleError(record)


class _Relay(logging.Handler):
    """父进程端: 交给同名记录器, 由它往上传到 ``amane`` 的处理器."""

    def emit(self, record: logging.LogRecord) -> None:
        logging.getLogger(record.name).handle(record)


def open_channel() -> tuple[LogChannel, QueueListener]:
    """父进程: 建队列与接收线程 (已启动). 子进程的级别与上下文取父进程此刻的; 子进程都退出后再 ``stop`` 接收线程 (先收完队列里剩下的)."""
    queue: Queue[logging.LogRecord] = multiprocessing.get_context("spawn").Queue()
    level = logging.getLogger("amane").getEffectiveLevel()
    context = {k: _plain(v) for k, v in structlog.contextvars.get_contextvars().items()}
    listener = QueueListener(queue, _Relay())
    listener.start()
    return LogChannel(queue, level, context), listener


def forward_logs(channel: LogChannel) -> None:
    """子进程入口里最先调用: 按父进程的级别配好 structlog, 记录只交给父进程 (不再自己输出)."""
    setup_logging(logging.getLevelName(channel.level))
    context = {**channel.context, "worker_pid": os.getpid()}
    structlog.contextvars.bind_contextvars(**context)
    logging.getLogger("amane").handlers = [_Forward(channel.queue, context)]
