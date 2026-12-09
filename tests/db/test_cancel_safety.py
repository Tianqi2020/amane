"""写事务中途被取消 (关停 / 取消任务) 后不得遗留写锁 (台账 Q85)."""

import asyncio
import random
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from amane.db.repos.base import ShieldedSession, run_uncancellable


async def _writer(engine, *, rows: int) -> None:
    async with ShieldedSession(engine, expire_on_commit=False) as session:
        await session.execute(text("INSERT INTO t VALUES (1)"))
        connection = await session.connection()
        for _ in range(rows):
            await connection.exec_driver_sql("SELECT * FROM t")
            await session.execute(text("SELECT * FROM t"))
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_mid_write_transaction_leaves_no_lock(tmp_path: Path) -> None:
    """随机时刻取消写事务, 取消后另一连接立即可写; 事务要么整体提交要么整体回滚."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}", connect_args={"timeout": 0.5})
    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t(x)")
    rng = random.Random(7)
    for _ in range(60):
        task = asyncio.create_task(_writer(engine, rows=5))
        await asyncio.sleep(rng.random() * 0.006)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with engine.begin() as conn:  # 遗留写锁时这里等满 0.5s 后抛 database is locked
            await conn.exec_driver_sql("INSERT INTO t VALUES (2)")
    await engine.dispose()


@pytest.mark.asyncio(loop_scope="function")
async def test_run_uncancellable_defers_cancel_until_done() -> None:
    """取消到来时操作先跑完, 再抛 CancelledError."""
    finished = False

    async def work() -> int:
        nonlocal finished
        await asyncio.sleep(0.05)
        finished = True
        return 1

    task = asyncio.create_task(run_uncancellable(work()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished is True
