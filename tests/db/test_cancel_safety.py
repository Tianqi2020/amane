"""写事务中途被取消 (关停 / 取消任务) 后不得遗留写锁 (台账 Q85)."""

import asyncio
import gc
import random
import time
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import amane.db.shielded as shielded
from amane.db.engine import create_async_engine_from_path
from amane.db.profiling import DbLogPolicy
from amane.db.shielded import new_session, run_uncancellable
from tests.helpers import LOAD_TOLERANT_TIMEOUT

_SLOW_CTE = "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 3000000) SELECT count(*) FROM c"


async def _writer(engine: AsyncEngine, *, rows: int, slow: bool = False) -> None:
    """一个事务写两行; 事务内穿插会话与连接两条路径的语句, 末尾提交."""
    async with new_session(engine) as session:
        await session.execute(text("INSERT INTO t VALUES (1)"))
        await session.execute(text("INSERT INTO t VALUES (1)"))
        connection = await session.connection()
        for _ in range(rows):
            await connection.exec_driver_sql("SELECT * FROM t")
            await session.execute(text("SELECT * FROM t"))
        if slow:
            await session.execute(text(_SLOW_CTE))
        await session.commit()


async def _engine(tmp_path: Path, kind: str) -> AsyncEngine:
    if kind == "plain":
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}", connect_args={"timeout": 0.5})
    else:  # 生产同构: 迁移后的库, busy_timeout 与慢路径监听都在
        engine = await create_async_engine_from_path(tmp_path / "prod.db", policy=DbLogPolicy())
    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t(x)")
    return engine


async def _count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int((await conn.exec_driver_sql("SELECT count(*) FROM t")).scalar_one())


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", ["plain", "production"])
@pytest.mark.parametrize("double_cancel", [False, True])
async def test_cancel_mid_write_transaction_leaves_no_lock(tmp_path: Path, kind: str, double_cancel: bool) -> None:
    """随机时刻取消 (含连续两次) 写事务: 取消后另一连接立即可写; 事务整体提交或整体回滚, 不留半截."""
    engine = await _engine(tmp_path, kind)
    rng = random.Random(7)
    before = 0
    for _ in range(40):
        task = asyncio.create_task(_writer(engine, rows=5))
        await asyncio.sleep(rng.random() * 0.006)
        task.cancel()
        if double_cancel:
            await asyncio.sleep(0)
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        after = await _count(engine)
        assert after - before in (0, 2), "事务只能整体提交或整体回滚"
        before = after
        async with engine.begin() as conn:  # 遗留写锁时这里等满忙等超时后抛 database is locked
            await conn.exec_driver_sql("INSERT INTO t VALUES (2)")
        before += 1
    await engine.dispose()


@pytest.mark.asyncio(loop_scope="function")
async def test_slow_statement_outlives_grace_and_still_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消时语句仍在跑且超过宽限: 继续等它结束 (不放弃取消屏蔽), 之后另一连接立即可写."""
    monkeypatch.setattr(shielded, "CANCEL_GRACE_S", 0.05)
    engine = await _engine(tmp_path, "production")
    cte_started = asyncio.Event()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _mark(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if "WITH RECURSIVE" in statement:
            cte_started.set()

    task = asyncio.create_task(_writer(engine, rows=1, slow=True))
    await asyncio.wait_for(cte_started.wait(), timeout=10)  # 慢 CTE 已交给驱动执行
    t0 = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - t0 > 0.05, "取消应等语句结束, 而不是立即送达"
    assert await _count(engine) == 0  # 取消送达在提交之前: 整体回滚
    async with engine.begin() as conn:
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


@pytest.mark.asyncio(loop_scope="function")
async def test_run_uncancellable_gives_up_on_a_hung_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 SQLite 的挂死 (永不结束的操作) 在上限后才被取消, 关停不会无限等."""
    monkeypatch.setattr(shielded, "CANCEL_GRACE_S", 0.02)
    monkeypatch.setattr(shielded, "CANCEL_WAIT_LIMIT_S", 0.1)
    task = asyncio.create_task(run_uncancellable(asyncio.Event().wait()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=LOAD_TOLERANT_TIMEOUT)


@pytest.mark.asyncio(loop_scope="function")
async def test_give_up_waits_for_inner_cleanup_before_reraising(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限到期后取消内层, 先有界地等内层收尾 (``_reap``) 再重抛; error 写明需要重启.

    前两轮只定义了 ``_reap`` 没在到期分支调用, 上面的挂死用例照样通过 (内层被取消立即结束, 等不等都一样);
    这里的内层被取消后还要一小段时间清理, 不等它收尾就重抛时 ``cleaned`` 仍为假, 漏接即失败.
    """
    from structlog.testing import capture_logs

    monkeypatch.setattr(shielded, "CANCEL_GRACE_S", 0.02)
    monkeypatch.setattr(shielded, "CANCEL_WAIT_LIMIT_S", 0.1)
    cleaned = False

    async def hung_then_slow_cleanup() -> None:
        nonlocal cleaned
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # 关连接之类的收尾
            cleaned = True
            raise

    with capture_logs() as logs:
        task = asyncio.create_task(run_uncancellable(hung_then_slow_cleanup()))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert cleaned is True, "到期分支应先等内层收尾再重抛"
    give_up = [e for e in logs if "giving up" in e["event"]]
    assert give_up and "restart" in give_up[0]["event"] and give_up[0]["settled"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_give_up_reap_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """内层被取消后迟迟不收尾: 等满 ``CANCEL_REAP_S`` 就重抛, 关停不被它拖住; 等待期间再来的取消不让它提前返回."""
    monkeypatch.setattr(shielded, "CANCEL_GRACE_S", 0.02)
    monkeypatch.setattr(shielded, "CANCEL_WAIT_LIMIT_S", 0.1)
    monkeypatch.setattr(shielded, "CANCEL_REAP_S", 0.3)
    release = asyncio.Event()

    async def stubborn() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()  # 取消只送一次, 这里不会再被打断
            raise

    task = asyncio.create_task(run_uncancellable(stubborn()))
    await asyncio.sleep(0.01)
    t0 = time.monotonic()
    task.cancel()
    await asyncio.sleep(0.15)  # 已进入收尾等待
    task.cancel()  # 再次取消: 仍等满上限
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    elapsed = time.monotonic() - t0
    assert 0.35 <= elapsed < 3, elapsed
    release.set()
    await asyncio.sleep(0.01)


@pytest.mark.asyncio(loop_scope="function")
async def test_reap_timeout_retrieves_late_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """收尾等不到而丢下的内层, 之后出错时异常被取走, 不报 "exception was never retrieved"."""
    monkeypatch.setattr(shielded, "CANCEL_REAP_S", 0.05)
    release = asyncio.Event()

    async def late_failure() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise RuntimeError("late failure") from None

    unretrieved: list[dict[str, object]] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, ctx: unretrieved.append(ctx))
    try:
        task = asyncio.ensure_future(late_failure())
        await asyncio.sleep(0)
        task.cancel()
        await shielded._reap(task)
        assert not task.done()
        release.set()
        await asyncio.sleep(0.02)
        assert task.done()
        del task
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)
    assert not [c for c in unretrieved if "never retrieved" in str(c.get("message"))], unretrieved
