"""(fork) 离线重算的多进程分片: 分发与按 id 顺序收回、子进程出错 / 退出 / 起不来、取消时不留子进程; 子进程的组装能起来.

子进程入口用本模块顶层的假入口 (spawn 按名字导入), 不组装真的刮削处理器; 真组装 (``worker_runtime``) 在本进程里冒烟.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import AsyncGenerator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import structlog

from amane.app.recompute_worker import worker_runtime
from amane.config import HotSettings
from amane.handlers import RecomputeHandler, RecomputePayload, ScrapeHandler
from amane.handlers.recompute_pool import (
    AUTO_MAX_PROCESSES,
    AUTO_MIN_MOVIES,
    PipeEnd,
    PoolBroken,
    PoolUnavailable,
    RecomputePool,
    WorkerJob,
    auto_processes,
    serve,
)
from amane.lineage import recompute as store_api
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.llm.shared_slots import SharedModelSlots, hold
from amane.observability.process_logs import forward_logs
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.handlers.sandbox_support import Factory, hot
from tests.schema_template import copy_schema

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


def _row(run_id: str, metadata_id: int) -> dict[str, Any]:
    row = store_api.result_row(
        run_id=run_id, metadata_id=metadata_id, number=f"N-{metadata_id}", variant="", status="same"
    )
    row["error"] = str(os.getpid())  # 借 error 列带回算它的进程号, 断言确实分给了不同进程
    return row


def ok_entry(conn: PipeEnd, job: WorkerJob) -> None:
    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        await asyncio.sleep(0.01 * len(ids))
        return [_row(job.run_id, i) for i in reversed(ids)]  # 故意倒序交回: 顺序由父进程按 ids 排

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def error_entry(conn: PipeEnd, job: WorkerJob) -> None:
    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        raise ValueError("boom in worker")

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def crash_entry(conn: PipeEnd, job: WorkerJob) -> None:
    conn.send(("ready", os.getpid()))
    conn.recv()
    os._exit(3)  # 模拟子进程崩溃: 不回话直接退出


def fail_start_entry(conn: PipeEnd, job: WorkerJob) -> None:
    conn.send(("error", "cannot open database"))


def slow_entry(conn: PipeEnd, job: WorkerJob) -> None:
    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        await asyncio.sleep(60)
        return []

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def slot_entry(conn: PipeEnd, job: WorkerJob) -> None:
    """每部片都占着模型名额睡一会儿 (同一子进程里几部同时抢); 进程号与占用起止时刻借 error 列带回."""

    async def one(i: int) -> dict[str, Any]:
        assert job.slots is not None
        async with hold(job.slots.llm):
            began = time.time()
            await asyncio.sleep(0.15)
            ended = time.time()
        row = _row(job.run_id, i)
        row["error"] = f"{os.getpid()} {began} {ended}"
        return row

    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        return list(await asyncio.gather(*(one(i) for i in ids)))

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def slots_flag_entry(conn: PipeEnd, job: WorkerJob) -> None:
    """交回的行里记下子进程收到的载荷是否允许调模型、有没有共用名额."""
    payload = RecomputePayload.model_validate_json(job.payload)

    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        rows = [_row(job.run_id, i) for i in ids]
        for row in rows:
            row["error"] = f"{payload.allow_model_calls} {job.slots is not None}"
        return rows

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def pace_entry(conn: PipeEnd, job: WorkerJob) -> None:
    """每部片按共用的发起间隔拿一次发起时刻 (各进程同一个单调时钟), 借 error 列带回."""

    async def one(i: int) -> dict[str, Any]:
        assert job.slots is not None
        await job.slots.pace("translate", 0.1)
        row = _row(job.run_id, i)
        row["error"] = f"{os.getpid()} {time.monotonic()}"
        return row

    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        return list(await asyncio.gather(*(one(i) for i in ids)))

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def log_entry(conn: PipeEnd, job: WorkerJob) -> None:
    """按父进程交来的通道转发日志: 每部片记一条 structlog 记录和一条普通 logging 记录."""
    assert job.logs is not None
    forward_logs(job.logs)
    log = structlog.get_logger("amane.test_worker")

    async def compute(batch_no: int, ids: list[int]) -> list[dict[str, Any]]:
        for i in ids:
            log.info("worker computed", film=i, where=Path("/x"))
            logging.getLogger("amane.test_worker").warning("plain %s", i)
            log.debug("too detailed", film=i)
        return [_row(job.run_id, i) for i in ids]

    conn.send(("ready", os.getpid()))
    asyncio.run(serve(conn, compute))


def _job(tmp_path: Path, run_id: str = "r1") -> WorkerJob:
    return WorkerJob(data_dir=str(tmp_path), run_id=run_id, payload=RecomputePayload().model_dump_json(), rating="{}")


async def _no_wait() -> None:
    return None


@pytest.mark.parametrize(
    ("movies", "requested", "cpus", "expected"),
    [
        (5000, None, 20, min(AUTO_MAX_PROCESSES, 6)),
        (5000, None, 64, AUTO_MAX_PROCESSES),
        (5000, None, 5, 1),
        (5000, None, None, 1),
        (AUTO_MIN_MOVIES - 1, None, 20, 1),
        (10, 3, 20, 3),
        (10, 0, 20, 1),
    ],
)
def test_auto_processes(
    monkeypatch: pytest.MonkeyPatch, movies: int, requested: int | None, cpus: int | None, expected: int
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert auto_processes(movies, requested) == expected


@pytest.mark.asyncio
async def test_pool_spreads_pieces_and_returns_rows_in_id_order(tmp_path: Path) -> None:
    pool = RecomputePool(ok_entry, _job(tmp_path), 2, piece=3)
    await pool.start()
    try:
        ids = [7, 3, 11, 5, 2, 13, 17, 19, 23, 29]
        rows = await pool.rows(0, ids, _no_wait)
        assert [r["metadata_id"] for r in rows] == ids
        assert len({r["error"] for r in rows}) == 2  # 两个子进程都分到了
        assert str(os.getpid()) not in {r["error"] for r in rows}
        again = await pool.rows(1, [41, 43], _no_wait)  # 下一批照常
        assert [r["metadata_id"] for r in again] == [41, 43]
    finally:
        await pool.close()
    assert pool.size == 0


@pytest.mark.parametrize("cap", [1, 2])
@pytest.mark.asyncio
async def test_shared_slots_cap_model_calls_across_worker_processes(tmp_path: Path, cap: int) -> None:
    """(fork) 父进程建的名额随启动参数交给子进程: 两个子进程、每个同时抢 3 部, 任何时刻占着名额的合计不超过上限."""
    slots = SharedModelSlots.create(llm=cap, cli=1)
    job = WorkerJob(
        data_dir=str(tmp_path), run_id="r1", payload=RecomputePayload().model_dump_json(), rating="{}", slots=slots
    )
    pool = RecomputePool(slot_entry, job, 2, piece=3)
    await pool.start()
    try:
        rows = await pool.rows(0, [1, 2, 3, 4, 5, 6], _no_wait)
    finally:
        await pool.close()
    spans = [(float(b), float(e)) for _, b, e in (r["error"].split() for r in rows)]
    assert len({r["error"].split()[0] for r in rows}) == 2  # 两个子进程都分到了
    edges = sorted([(b, 1) for b, _ in spans] + [(e, -1) for _, e in spans], key=lambda x: (x[0], x[1]))
    running = peak = 0
    for _, step in edges:
        running += step
        peak = max(peak, running)
    assert 1 <= peak <= cap


@pytest.mark.asyncio
async def test_shared_pace_spaces_request_starts_across_worker_processes(tmp_path: Path) -> None:
    """(fork) 同一客户端的发起间隔各子进程合计: 两个子进程同时抢, 相邻两次发起仍至少隔一个间隔."""
    job = replace(_job(tmp_path), slots=SharedModelSlots.create(llm=4, cli=1))
    pool = RecomputePool(pace_entry, job, 2, piece=3)
    await pool.start()
    try:
        rows = await pool.rows(0, [1, 2, 3, 4, 5, 6], _no_wait)
    finally:
        await pool.close()
    assert len({r["error"].split()[0] for r in rows}) == 2
    starts = sorted(float(r["error"].split()[1]) for r in rows)
    # 记的是被唤醒的时刻, 唤醒比约好的时刻晚多少不定: 前一次晚、后一次准时, 相邻差就少这么多.
    # Windows 的单调时钟精度到 0.1 微秒, 事件循环的等待却按系统计时器周期 (默认 1/64 秒) 醒来, 不能拿时钟精度估
    tick = time.get_clock_info("monotonic").resolution
    wake_slack = 1 / 64 if sys.platform == "win32" else 0.005
    assert min(b - a for a, b in pairwise(starts)) >= 0.1 - wake_slack - 2 * tick


@pytest.mark.asyncio
async def test_worker_logs_reach_the_parent_with_task_context(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """(fork) 子进程按父进程的级别记日志, 经队列交回父进程 (收尾时收完); structlog 记录保留成字典, 带上父进程的上下文与子进程号."""
    caplog.set_level(logging.INFO, logger="amane")
    structlog.contextvars.bind_contextvars(task_id=4242)
    try:
        pool = RecomputePool(log_entry, _job(tmp_path), 1, piece=2)
        await pool.start()
        try:
            await pool.rows(0, [1, 2], _no_wait)
        finally:
            await pool.close()
    finally:
        structlog.contextvars.unbind_contextvars("task_id")
    mine = [r for r in caplog.records if r.name == "amane.test_worker"]
    events = [r.msg for r in mine if isinstance(r.msg, dict)]
    plain = [r for r in mine if not isinstance(r.msg, dict)]
    assert [(e["event"], e["film"], e["where"], e["task_id"]) for e in events] == [
        ("worker computed", 1, str(Path("/x")), 4242),  # 不能跨进程的值按 str() 交回, 分隔符随平台
        ("worker computed", 2, str(Path("/x")), 4242),
    ]
    assert all(isinstance(e["worker_pid"], int) and e["worker_pid"] != os.getpid() for e in events)
    assert [(r.getMessage(), r.levelno, r.__dict__["task_id"]) for r in plain] == [
        ("plain 1", logging.WARNING, 4242),
        ("plain 2", logging.WARNING, 4242),
    ]


@pytest.mark.parametrize(("entry", "message"), [(error_entry, "boom in worker"), (crash_entry, "意外退出")])
@pytest.mark.asyncio
async def test_worker_error_or_exit_breaks_the_batch(tmp_path: Path, entry: Any, message: str) -> None:
    pool = RecomputePool(entry, _job(tmp_path), 1, piece=2)
    await pool.start()
    try:
        with pytest.raises(PoolBroken, match=message):
            await pool.rows(0, [1, 2, 3, 4], _no_wait)
    finally:
        await pool.close(force=True)


@pytest.mark.asyncio
async def test_worker_that_cannot_start_reports_unavailable(tmp_path: Path) -> None:
    pool = RecomputePool(fail_start_entry, _job(tmp_path), 1, piece=2)
    with pytest.raises(PoolUnavailable, match="cannot open database"):
        await pool.start()
    assert pool.size == 0


@pytest.mark.asyncio
async def test_cancel_kills_worker_processes(tmp_path: Path) -> None:
    pool = RecomputePool(slow_entry, _job(tmp_path), 1, piece=1)
    await pool.start()
    processes = [w.process for w in pool._workers]
    task = asyncio.create_task(pool.rows(0, [1], _no_wait))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    began = time.monotonic()
    await pool.close(force=True)
    assert time.monotonic() - began < 10
    assert all(not p.is_alive() for p in processes)


# ---- 接进重算任务 ----


@pytest_asyncio.fixture
async def layers(tmp_path: Path) -> AsyncGenerator[tuple[LineageStore, SourcesStore]]:
    lineage = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db")
    lineage_runtime.set_store(lineage)
    sources_runtime.set_store(sources)
    yield lineage, sources
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await lineage.close()
    await sources.close()


@pytest.mark.parametrize(
    ("entry", "processes", "used"),
    [(ok_entry, 2, 2), (fail_start_entry, 2, 1)],
)
@pytest.mark.asyncio
async def test_recompute_task_uses_worker_processes_or_falls_back(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    layers: tuple[LineageStore, SourcesStore],
    entry: Any,
    processes: int,
    used: int,
) -> None:
    """给了子进程入口: 分给子进程算, 结果按 id 顺序落表、计数与游标照旧; 子进程起不来退回本进程 (这里本进程的影片都不存在, 记 failed)."""
    lineage, _ = layers
    scrape = ScrapeHandler(repo=repo, factory=Factory({}), resource_store=resource_store, pipeline_config=hot([]))
    handler = RecomputeHandler(repo, scrape, lambda: HotSettings().rating, worker=(entry, tmp_path))
    ids = [101, 102, 103, 104, 105]
    done = await handler.handle(
        RecomputePayload(scope="metadata_ids", metadata_ids=ids, batch=3, processes=processes, max_per_second=200)
    )
    assert done.result is not None and done.result.processes == used
    assert done.result.done == 5 and done.result.last_id == 105
    if used > 1:
        assert done.result.same == 5
        rows = [await store_api.get_result(lineage, i) for i in ids]
        assert all(r is not None and r["status"] == "same" for r in rows)
    else:
        assert done.result.failed == 5


@pytest.mark.parametrize("allow_model_calls", [True, False])
@pytest.mark.asyncio
async def test_recompute_with_model_calls_also_uses_worker_processes_with_shared_slots(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    layers: tuple[LineageStore, SourcesStore],
    allow_model_calls: bool,
) -> None:
    """(fork) 允许调模型时同样分给子进程, 子进程收到原样的载荷与共用名额; 不调模型时不建名额."""
    lineage, _ = layers
    scrape = ScrapeHandler(repo=repo, factory=Factory({}), resource_store=resource_store, pipeline_config=hot([]))
    handler = RecomputeHandler(repo, scrape, lambda: HotSettings().rating, worker=(slots_flag_entry, tmp_path))
    ids = [201, 202, 203]
    done = await handler.handle(
        RecomputePayload(
            scope="metadata_ids",
            metadata_ids=ids,
            processes=2,
            max_per_second=200,
            allow_model_calls=allow_model_calls,
        )
    )
    assert done.result is not None and done.result.processes == 2 and done.result.same == 3
    rows = [await store_api.get_result(lineage, i) for i in ids]
    assert {r["error"] for r in rows if r is not None} == {f"{allow_model_calls} {allow_model_calls}"}


@pytest.mark.asyncio
async def test_worker_runtime_assembles_read_only_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """子进程的组装在本进程里冒烟: 按数据目录的设置建出重算处理器, 能算 (不存在的影片记 failed); 主库与 lineage.db 连接只读."""
    copy_schema(tmp_path / "amane.db")
    owner = LineageStore(tmp_path / "lineage.db")  # 表由服务进程建好, 子进程不建
    await owner.connection()
    await owner.close()
    monkeypatch.setenv("AMANE_DATA_DIR", str(tmp_path))
    payload = RecomputePayload()
    async with worker_runtime(tmp_path) as runtime:
        assert isinstance(runtime.handler, RecomputeHandler)
        assert lineage_runtime.get_store() is not None and sources_runtime.get_store() is runtime.sources
        rows = await runtime.handler.compute(
            [999], payload, runtime.sources, HotSettings().rating, "smoke", None, gate=asyncio.Semaphore(1)
        )
        assert [r["status"] for r in rows] == ["failed"]
        with pytest.raises(Exception, match="readonly"):
            await runtime.repo.upsert_metadata(number="RO-001")
        lineage = lineage_runtime.get_store()
        assert lineage is not None
        with pytest.raises(Exception, match="readonly"):
            await lineage.record_changes("RO-001", "", [], fields=["title"], source="smoke")
    assert lineage_runtime.get_store() is None and sources_runtime.get_store() is None


@pytest.mark.asyncio
async def test_worker_runtime_refuses_other_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("AMANE_DATA_DIR", str(other))
    with pytest.raises(RuntimeError, match="数据目录"):
        async with worker_runtime(tmp_path):
            pass
