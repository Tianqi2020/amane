"""(fork) 进程级日志的写盘放到单独的线程.

磁盘忙时, 写 ``app.log`` / ``request.log`` / 控制台的写入与 flush 会让记日志的线程 (常是事件循环) 停几秒.
这里把这些处理器换成「调用线程里排好版, 写入交给写日志线程」. 排版留在调用线程, 所以上下文变量 (task_id 等)、异常文本、
时间与记录当时的参数都和原来一样; 单一队列、单一写线程, 先后顺序不变. 每个任务自己的 ``task.log`` 与 WebSocket 转发不经过这里.

队列超过上限后: WARNING 以下的丢弃并计数, 之后补记一条丢了几条; WARNING 及以上照样放入, 不丢也不等 (上限只管得住低级别).
队列用可重入的 ``SimpleQueue``: 放入途中触发垃圾回收、回收时又记日志, 不会锁死自己.
ERROR 及以上入队后最多等 ``error_wait_s`` 秒到写完; 等不到 (磁盘卡住) 就不再等, 直到队列重新排空.
进程被强杀时队列里没写完的会丢; 正常退出经 ``atexit`` 写完.
"""

from __future__ import annotations

import atexit
import logging
import queue
import threading
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler

from .rotation import KeepingRotatingFileHandler

__all__ = ["LogQueue", "enable_log_queue", "stop_log_queue"]

_LOGGERS = ("amane", "amane.request")
_MAX_RECORDS = 20_000
_ERROR_WAIT_S = 0.2
_STOP_WAIT_S = 10.0


@dataclass
class _Entry:
    handler: _Queued
    record: logging.LogRecord
    """``msg`` 已是排好版的整行."""
    written: threading.Event | None = None


class _Queued(logging.Handler):
    """顶替原处理器: 用它原来的格式器排版, 写入 (含轮转) 仍由原处理器在写线程做."""

    def __init__(self, owner: LogQueue, target: logging.Handler) -> None:
        super().__init__(target.level)
        self.owner = owner
        self.target = target
        self.original_formatter = target.formatter
        self.setFormatter(target.formatter)
        self.filters = list(target.filters)
        self.dropped = 0

    def handle(self, record: logging.LogRecord) -> bool:
        # 不加处理器锁: 排版与入队本身线程安全, 持锁等写完会让别的线程跟着停.
        if not self.filter(record):
            return False
        self.emit(record)
        return True

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.owner.put(self, _rendered(record, self.format(record)))
        except Exception:
            self.handleError(record)


def _rendered(record: logging.LogRecord, line: str) -> logging.LogRecord:
    return logging.makeLogRecord(
        {
            "name": record.name,
            "levelno": record.levelno,
            "levelname": record.levelname,
            "created": record.created,
            "msg": line,
        }
    )


class LogQueue:
    def __init__(self, maxsize: int = _MAX_RECORDS, error_wait_s: float = _ERROR_WAIT_S) -> None:
        self._queue: queue.SimpleQueue[_Entry | None] = queue.SimpleQueue()
        self._maxsize = maxsize
        self._error_wait_s = error_wait_s
        self._stalled = False
        self._stopped = False
        self._lock = threading.RLock()  # 持锁时也可能经垃圾回收再记日志
        self._installed: list[tuple[logging.Logger, _Queued]] = []
        self._plain = logging.Formatter("%(message)s")
        self._writer = threading.Thread(target=self._run, name="log-writer", daemon=True)
        self._writer.start()

    def install(self, logger: logging.Logger) -> None:
        """把 ``logger`` 上写流 / 文件的处理器换到队列后面, 次序不变; 已换过的不动."""
        handlers = list(logger.handlers)
        for index, handler in enumerate(handlers):
            if type(handler) not in (
                logging.StreamHandler,
                RotatingFileHandler,
                KeepingRotatingFileHandler,
            ):  # 只换装过的几种
                continue
            front = _Queued(self, handler)
            handler.setFormatter(self._plain)
            handlers[index] = front
            self._installed.append((logger, front))
        logger.handlers = handlers

    def put(self, handler: _Queued, record: logging.LogRecord) -> None:
        if self._stopped or threading.current_thread() is self._writer:
            handler.target.handle(record)
            return
        urgent = record.levelno >= logging.ERROR
        entry = _Entry(handler, record, threading.Event() if urgent and not self._stalled else None)
        if record.levelno < logging.WARNING and self._queue.qsize() >= self._maxsize:
            with self._lock:
                handler.dropped += 1
            return
        self._queue.put(entry)
        if entry.written is not None and not entry.written.wait(self._error_wait_s):
            self._stalled = True

    def _run(self) -> None:
        while (entry := self._queue.get()) is not None:
            self._write(entry)
            if self._queue.empty():
                self._stalled = False

    def _write(self, entry: _Entry) -> None:
        handler = entry.handler
        try:
            if handler.dropped:
                with self._lock:
                    count, handler.dropped = handler.dropped, 0
                self._report_dropped(handler, count)
            handler.target.handle(entry.record)
        except Exception:
            handler.handleError(entry.record)  # 写线程不能因为一条记录退出
        finally:
            if entry.written is not None:
                entry.written.set()

    def _report_dropped(self, handler: _Queued, count: int) -> None:
        record = logging.LogRecord(__name__, logging.WARNING, __file__, 0, "log records dropped", (), None)
        record.__dict__["count"] = count
        handler.target.handle(_rendered(record, handler.format(record)))

    def stop(self, timeout: float = _STOP_WAIT_S) -> None:
        """写完队列里的记录、停下写线程, 并把原处理器装回去."""
        if self._stopped:
            return
        self._queue.put(None)
        self._writer.join(timeout)
        if self._writer.is_alive():
            # 磁盘一直卡着: 不为日志挡住退出. 此后的记录仍只入队 (直接写会等写线程手里的锁).
            self._stalled = True
            self._forget_targets()
            return
        self._stopped = True  # 此后直接写
        while not self._queue.empty():  # 哨兵之后才入队的
            if (late := self._queue.get_nowait()) is not None:
                self._write(late)
        for logger, front in self._installed:
            front.target.setFormatter(front.original_formatter)
            logger.handlers = [front.target if h is front else h for h in logger.handlers]
        self._installed.clear()

    def _forget_targets(self) -> None:
        """从标准库的退出清单里摘掉原处理器: ``logging.shutdown`` 会逐个加锁再 flush, 会一直等卡住的写线程放锁.
        用了标准库的内部清单, 因为没有公开接口能只让它跳过某个处理器; 这几个处理器随进程退出, 不 flush 不再多丢什么."""
        targets = [front.target for _, front in self._installed]
        with logging._lock:  # ty: ignore[missing-attribute]
            logging._handlerList[:] = [ref for ref in logging._handlerList if ref() not in targets]  # ty: ignore[missing-attribute]


_current: LogQueue | None = None


def enable_log_queue() -> None:
    """``setup_logging`` 之后调用; 可重复调."""
    global _current  # noqa: PLW0603 日志写盘线程进程内只有一个
    if _current is None:
        _current = LogQueue()
        atexit.register(stop_log_queue)
    for name in _LOGGERS:
        _current.install(logging.getLogger(name))


def stop_log_queue() -> None:
    global _current  # noqa: PLW0603 日志写盘线程进程内只有一个
    if _current is not None:
        _current.stop()
        _current = None
