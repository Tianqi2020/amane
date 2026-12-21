"""(fork) 离线重算的多进程分片. 一个 Python 进程同一时刻只有一个线程在算 (GIL), 全库重算的聚合、规整与比对因此只用到一个核.

父进程 (``RecomputeHandler``) 只管分发与落表: 把一批影片切成小份, 交给空着的子进程, 收回结果行后由调用方按 id 顺序落表;
游标、计数、续跑与取消语义都不变. 子进程按服务进程同一份配置组装刮削处理器, 只读主库、来源库、第二层与各缓存, 不落表
(组装与子进程入口在 ``app/recompute_worker.py``, 经构造参数注入, 本模块不反向依赖 app 层).

子进程用 spawn 启动 (Windows 只有 spawn; Linux 默认的 fork 会复制父进程里正在跑的事件循环与线程); 打包版靠入口脚本里的
``multiprocessing.freeze_support()`` 让同一个 exe 认出自己是子进程.
"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import os
import sys
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from logging.handlers import QueueListener
from multiprocessing.process import BaseProcess
from typing import Any, Literal

import structlog

from ..llm.shared_slots import SharedModelSlots
from ..observability.process_logs import LogChannel, open_channel

# 管道两端的类型随平台不同 (Windows 上 ``Pipe()`` 给的是 ``PipeConnection``, 不是 ``Connection`` 的子类).
if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as PipeEnd
else:
    from multiprocessing.connection import Connection as PipeEnd

logger = structlog.get_logger()

START_TIMEOUT_SECONDS = 300.0
"""子进程组装处理器 (导入、开库、建网络栈) 的时限; 超时当作起不来."""
STOP_TIMEOUT_SECONDS = 10.0
"""正常收尾时等子进程自己退出的时间, 之后强制结束."""
AUTO_MAX_PROCESSES = 6
"""自动选进程数时的上限: 再多主要是争数据库读与内存, 收益递减."""
AUTO_MIN_MOVIES = 300
"""自动模式下影片少于这么多就不开子进程: 子进程组装要几秒, 小范围在本进程里算更快."""

type Reply = tuple[Literal["ready", "rows", "error"], Any]
"""子进程发回的消息: ``("ready", pid)`` / ``("rows", 结果行列表)`` / ``("error", 出错说明)``."""


@dataclass(frozen=True, slots=True)
class WorkerJob:
    """交给子进程的说明 (随启动参数 pickle). ``payload`` / ``rating`` 是 JSON, 子进程按同一份载荷与评分设置算; 其余设置由子进程从 ``data_dir`` 读.
    ``slots``: 允许调模型时各子进程共用的模型请求状态 (``llm/shared_slots.py``); ``logs``: 日志转回父进程的通道 (``RecomputePool.start`` 填);
    这两样只能这样在启动时交过去."""

    data_dir: str
    run_id: str
    payload: str
    rating: str
    slots: SharedModelSlots | None = None
    logs: LogChannel | None = None


type WorkerEntry = Callable[[PipeEnd, WorkerJob], None]
"""子进程入口 (模块顶层函数, spawn 要能按名字导入)."""


class PoolUnavailable(RuntimeError):
    """子进程起不来 (组装失败、超时): 调用方退回本进程计算."""


class PoolBroken(RuntimeError):
    """运行中子进程出错或意外退出: 这一批作废, 任务按失败收尾 (已落表的批次可用 run_id 续跑)."""


def auto_processes(movies: int, requested: int | None) -> int:
    """本次用几个子进程; 1 表示不开子进程, 在本进程里算. 允许调模型时同样开: 模型并发名额由父进程建、各子进程共用 (``WorkerJob.slots``).

    ``requested`` 为空时自动: 影片够多才开, 取逻辑核数的三分之一, 不超过 ``AUTO_MAX_PROCESSES`` (每个子进程常驻约 0.5 GB 内存).
    """
    if requested is not None:
        return max(1, requested)
    if movies < AUTO_MIN_MOVIES:
        return 1
    return max(1, min(AUTO_MAX_PROCESSES, (os.cpu_count() or 1) // 3))


@dataclass(slots=True)
class _Worker:
    process: BaseProcess
    conn: PipeEnd
    pid: int | None = None


class RecomputePool:
    """一次重算运行期间的一组子进程. ``start`` 起齐后才可 ``rows``; 用完必须 ``close`` (取消 / 出错时 ``force``)."""

    def __init__(self, entry: WorkerEntry, job: WorkerJob, processes: int, *, piece: int) -> None:
        self._entry = entry
        self._job = job
        self._processes = processes
        self._piece = max(1, piece)
        self._workers: list[_Worker] = []
        self._listener: QueueListener | None = None

    @property
    def size(self) -> int:
        return len(self._workers)

    async def start(self) -> None:
        """起子进程并等每个报告组装完成; 任何一个起不来就全部结束并抛 ``PoolUnavailable``. 子进程的日志经 ``job.logs`` 转回本进程."""
        ctx = multiprocessing.get_context("spawn")
        began = time.monotonic()
        channel, self._listener = open_channel()
        job = replace(self._job, logs=channel)
        try:
            for _ in range(self._processes):
                parent, child = ctx.Pipe()
                process = ctx.Process(target=self._entry, args=(child, job), daemon=True)
                process.start()
                child.close()  # 子进程那一端只留给子进程: 子进程退出时父进程的 recv 才会收到 EOF
                self._workers.append(_Worker(process, parent))
            replies = await asyncio.wait_for(
                asyncio.gather(*(asyncio.to_thread(w.conn.recv) for w in self._workers)), START_TIMEOUT_SECONDS
            )
        except (OSError, EOFError, TimeoutError) as exc:
            await self.close(force=True)
            raise PoolUnavailable(f"重算子进程没能启动: {type(exc).__name__}: {exc}") from exc
        except BaseException:
            await self.close(force=True)
            raise
        for worker, reply in zip(self._workers, replies, strict=True):
            kind, value = reply
            if kind != "ready":
                await self.close(force=True)
                raise PoolUnavailable(f"重算子进程没能启动: {value}")
            worker.pid = value
        logger.info(
            "recompute worker processes ready",
            processes=self.size,
            pids=[w.pid for w in self._workers],
            seconds=round(time.monotonic() - began, 1),
        )

    async def rows(
        self, batch_no: int, ids: Sequence[int], before_each: Callable[[], Awaitable[None]]
    ) -> list[dict[str, Any]]:
        """算一批: 切成每份 ``piece`` 部, 谁空着交给谁 (先算完的多拿); 返回结果行, 按 ``ids`` 的顺序.

        ``before_each`` 在每部片交出去之前调用一次 (限速). 子进程出错或退出时抛 ``PoolBroken``.
        """
        pieces = [list(ids[i : i + self._piece]) for i in range(0, len(ids), self._piece)]
        queue: asyncio.Queue[list[int]] = asyncio.Queue()
        for piece in pieces:
            queue.put_nowait(piece)
        got: dict[int, dict[str, Any]] = {}

        async def drive(worker: _Worker) -> None:
            while not queue.empty():
                piece = queue.get_nowait()
                for _ in piece:
                    await before_each()
                try:
                    worker.conn.send((batch_no, piece))
                    kind, value = await asyncio.to_thread(worker.conn.recv)
                except (OSError, EOFError) as exc:
                    raise PoolBroken(f"重算子进程 {worker.pid} 意外退出: {type(exc).__name__}") from exc
                if kind != "rows":
                    raise PoolBroken(f"重算子进程 {worker.pid} 出错: {value}")
                for row in value:
                    got[int(row["metadata_id"])] = row

        tasks = [asyncio.create_task(drive(w)) for w in self._workers]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        missing = [i for i in ids if i not in got]
        if missing:
            raise PoolBroken(f"重算子进程少交了 {len(missing)} 部的结果")
        return [got[i] for i in ids]

    async def close(self, *, force: bool = False) -> None:
        """正常收尾: 通知子进程退出并等一会儿; ``force`` (取消 / 出错) 直接结束. 收尾后仍活着的一律强制结束."""
        workers, self._workers = self._workers, []
        if not force:
            for worker in workers:
                with contextlib.suppress(OSError):
                    worker.conn.send(None)
            deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
            for worker in workers:
                await asyncio.to_thread(worker.process.join, max(0.0, deadline - time.monotonic()))
        for worker in workers:
            if worker.process.is_alive():
                worker.process.kill()
            await asyncio.to_thread(worker.process.join, STOP_TIMEOUT_SECONDS)
            worker.conn.close()
        if self._listener is not None:  # 子进程都退出了: 收完队列里剩下的日志再停
            listener, self._listener = self._listener, None
            await asyncio.to_thread(listener.stop)


async def serve(conn: PipeEnd, compute: Callable[[int, list[int]], Awaitable[Sequence[Mapping[str, Any]]]]) -> None:
    """子进程的收发循环: 收到 ``(批号, ids)`` 就算并交回结果行, 收到 ``None`` 或父进程断开就结束.

    组装完成之后才调用 (调用前先发 ``("ready", pid)``). 计算抛出时把出错说明发回父进程再结束.
    """
    while True:
        try:
            message = await asyncio.to_thread(conn.recv)
        except EOFError, OSError:
            return  # 父进程没了 (被结束或崩溃): 子进程跟着退出
        if message is None:
            return
        batch_no, ids = message
        try:
            rows = await compute(batch_no, ids)
        except Exception:
            conn.send(("error", traceback.format_exc(limit=8)[-2000:]))
            return
        conn.send(("rows", list(rows)))
