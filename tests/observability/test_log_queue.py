"""(fork) 写日志放单独线程: 内容与直接写一致, 次序不变, 写盘卡住时调用方不跟着停, 队列满时 WARNING 以上不丢也不等."""

from __future__ import annotations

import io
import json
import logging
import threading
from logging.handlers import RotatingFileHandler
from typing import TYPE_CHECKING, Any

import pytest
import structlog

from amane.observability import setup_logging
from amane.observability.log_queue import LogQueue, enable_log_queue, stop_log_queue

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    loggers = [logging.getLogger("amane"), logging.getLogger("amane.request")]
    for logger in loggers:
        logger.handlers.clear()
    structlog.contextvars.clear_contextvars()
    structlog.reset_defaults()
    yield
    stop_log_queue()
    for logger in loggers:
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()
    structlog.contextvars.clear_contextvars()


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class _Gate(io.StringIO):
    """写入先等放行: 模拟磁盘卡住."""

    def __init__(self) -> None:
        super().__init__()
        self.open = threading.Event()
        self.writing = threading.Event()

    def write(self, text: str) -> int:
        self.writing.set()
        assert self.open.wait(30)
        return super().write(text)


def _gated(maxsize: int = 100, error_wait_s: float = 0.05) -> tuple[logging.Logger, _Gate, LogQueue]:
    logger = logging.getLogger("amane")
    logger.setLevel(logging.DEBUG)
    gate = _Gate()
    logger.addHandler(logging.StreamHandler(gate))
    log_queue = LogQueue(maxsize=maxsize, error_wait_s=error_wait_s)
    log_queue.install(logger)
    return logger, gate, log_queue


def test_file_lines_keep_context_exception_and_order(tmp_path: Path) -> None:
    setup_logging(level="DEBUG", log_dir=tmp_path)
    enable_log_queue()
    enable_log_queue()  # 重复调用不套第二层
    plain = logging.getLogger("amane.test")
    bound = structlog.get_logger("amane.test")
    mutable = ["原值"]

    structlog.contextvars.bind_contextvars(task_id=7)
    plain.info("stdlib %s", mutable)
    bound.info("bound", items=mutable)
    try:
        raise ValueError("出错原因")
    except ValueError:
        plain.exception("stdlib failed")
        bound.error("bound failed", exc_info=True)
    mutable[0] = "改过"
    structlog.contextvars.clear_contextvars()  # 写线程写的时候调用方的上下文早已换掉
    for index in range(200):
        plain.info("n%d", index)
    logging.getLogger("amane.request").info("request completed")
    stop_log_queue()

    records = _records(tmp_path / "app.log")
    head = records[:4]
    assert [r["event"] for r in head] == ["stdlib ['原值']", "bound", "stdlib failed", "bound failed"]
    assert all(r["task_id"] == 7 and r["timestamp"].endswith("Z") for r in head)
    assert head[1]["items"] == ["原值"]
    assert all("出错原因" in r["exception"] for r in head[2:])
    assert [r["event"] for r in records[4:]] == [f"n{i}" for i in range(200)]
    assert "task_id" not in records[4]
    assert [r["event"] for r in _records(tmp_path / "request.log")] == ["request completed"]


def test_rotation_and_restore(tmp_path: Path) -> None:
    logger = logging.getLogger("amane")
    logger.setLevel(logging.INFO)
    target = RotatingFileHandler(tmp_path / "app.log", maxBytes=200, backupCount=3, encoding="utf-8")
    formatter = logging.Formatter("%(levelname)s %(message)s")
    target.setFormatter(formatter)
    logger.addHandler(target)
    log_queue = LogQueue()
    log_queue.install(logger)
    for index in range(30):
        logger.info("line %02d %s", index, "x" * 30)
    log_queue.stop()

    files = sorted(tmp_path.glob("app.log*"))
    assert len(files) == 4
    assert (tmp_path / "app.log").read_text(encoding="utf-8").splitlines()[-1].startswith("INFO line 29 ")
    assert logger.handlers == [target] and target.formatter is formatter


def _returns(function: Callable[[], None]) -> bool:
    """在另一个线程里调用, 限时内返回为真: 卡死时测试失败而不是挂住."""
    worker = threading.Thread(target=function, daemon=True)
    worker.start()
    worker.join(10)
    return not worker.is_alive()


def test_stuck_disk_does_not_hold_up_the_caller_and_full_queue_keeps_warnings() -> None:
    logger, gate, log_queue = _gated(maxsize=5)
    logger.info("first")
    assert gate.writing.wait(10)  # 写线程卡在第一条, 下面的都进队列
    for index in range(20):
        logger.info("info %d", index)  # 全部立即返回: 装得下 5 条, 其余丢弃
    returned = _returns(lambda: logger.warning("kept warning"))  # 写线程还卡着, 队列已满
    gate.open.set()
    assert returned
    log_queue.stop()

    lines = gate.getvalue().splitlines()
    assert lines[0] == "first"
    assert [line for line in lines if line.startswith("info")] == [f"info {i}" for i in range(5)]
    assert lines.count("log records dropped") == 1
    assert lines[-1] == "kept warning"


def test_logging_again_while_putting_or_counting_does_not_deadlock() -> None:
    """垃圾回收可能在持计数锁时、或正在放入队列时触发, 回收里又记日志."""
    logger, gate, log_queue = _gated(maxsize=1)
    real = log_queue._queue
    nested: list[str] = []

    class Reentrant:
        def put(self, item: Any) -> None:
            if not nested:
                nested.append("put")
                logger.warning("nested in put")
            real.put(item)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    def log() -> None:
        log_queue._queue = Reentrant()  # type: ignore[assignment]
        logger.warning("outer")
        with log_queue._lock:
            logger.info("dropped while counting")  # 队列已超上限: 计数要再取同一把锁

    returned = _returns(log)
    gate.open.set()
    assert returned
    log_queue.stop()
    lines = gate.getvalue().splitlines()
    assert {"nested in put", "outer"} <= set(lines) and "dropped while counting" not in lines


def test_stop_gives_up_on_a_stuck_disk_without_leaving_exit_to_wait_for_it() -> None:
    logger, gate, log_queue = _gated()
    front = logger.handlers[0]
    logger.info("stuck")
    assert gate.writing.wait(10)

    def stop() -> None:
        log_queue.stop(timeout=0.1)
        logger.warning("after stop")  # 不直接写, 否则要等写线程手里的锁

    returned = _returns(stop)
    listed = [ref() for ref in logging._handlerList]  # type: ignore[attr-defined]
    gate.open.set()
    assert returned
    assert front.target not in listed  # type: ignore[attr-defined]


def test_error_is_on_disk_when_the_call_returns() -> None:
    logger, gate, log_queue = _gated(error_wait_s=5)
    gate.open.set()
    logger.info("before")
    logger.error("boom")
    assert gate.getvalue() == "before\nboom\n"
    log_queue.stop()


def test_error_waits_only_once_while_the_disk_is_stuck(monkeypatch: pytest.MonkeyPatch) -> None:
    logger, gate, log_queue = _gated()
    waits: list[float | None] = []
    real_wait = threading.Event.wait

    def counting(event: threading.Event, timeout: float | None = None) -> bool:
        if timeout == 0.05:
            waits.append(timeout)
        return real_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", counting)
    for index in range(5):
        logger.error("e%d", index)
    assert len(waits) == 1
    monkeypatch.undo()
    gate.open.set()
    log_queue.stop()
    assert gate.getvalue().splitlines() == [f"e{i}" for i in range(5)]
