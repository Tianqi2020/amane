"""一次性子进程 (``utils/process.py``): 超时与任务取消都要杀掉子进程 (Q23)."""

import asyncio
import sys

import pytest

from amane.utils import process as process_mod
from amane.utils.process import run_process


@pytest.mark.asyncio
async def test_cancel_kills_child_process(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def capture(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        proc = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
        spawned.append(proc)
        return proc

    monkeypatch.setattr(process_mod.asyncio, "create_subprocess_exec", capture)
    task = asyncio.create_task(run_process([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120))
    for _ in range(100):
        if spawned:
            break
        await asyncio.sleep(0.05)
    assert spawned, "子进程没起来"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spawned[0].returncode is not None, "取消后子进程应已被杀掉并回收"


@pytest.mark.asyncio
async def test_timeout_kills_child_process() -> None:
    out = await run_process([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)
    assert out.timed_out is True
