"""run_SR() 同时运行数上限."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from amane.config import SrConfig
from amane.sr import run as run_module
from amane.sr.run import SrResult, _ConcurrencyGate, run_SR
from tests.helpers import LOAD_TOLERANT_TIMEOUT


def test_sr_concurrency_config_bounds() -> None:
    assert SrConfig().concurrency == 2
    with pytest.raises(ValueError):
        SrConfig(concurrency=0)
    with pytest.raises(ValueError):
        SrConfig(concurrency=17)


class _Probe:
    def __init__(self) -> None:
        self.current = 0
        self.peak = 0
        self.release = asyncio.Event()

    async def __call__(self, *_args, **_kwargs) -> SrResult:
        self.current += 1
        self.peak = max(self.peak, self.current)
        await self.release.wait()
        self.current -= 1
        return SrResult(True)


@pytest.mark.asyncio(loop_scope="function")
async def test_run_sr_limits_concurrent_runs(tmp_path: Path) -> None:
    probe = _Probe()
    cfg = SrConfig(concurrency=2)
    with patch.object(run_module, "_run_SR", probe):
        jobs = [asyncio.create_task(run_SR(tmp_path / "i", tmp_path / "o", cfg, tmp_path)) for _ in range(6)]
        await asyncio.sleep(0.1)
        assert probe.current == 2
        probe.release.set()
        results = await asyncio.gather(*jobs)
    assert probe.peak == 2
    assert all(r.success for r in results)
    assert run_module._gate.active == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_gate_limit_change_applies_to_new_runs(tmp_path: Path) -> None:
    """热改上限后, 之后的启动按新值放行; 已在跑的不受影响."""
    probe = _Probe()
    with patch.object(run_module, "_run_SR", probe):
        first = [
            asyncio.create_task(run_SR(tmp_path / "i", tmp_path / "o", SrConfig(concurrency=1), tmp_path))
            for _ in range(3)
        ]
        await asyncio.sleep(0.05)
        assert probe.current == 1
        wide = SrConfig(concurrency=4)
        extra = [asyncio.create_task(run_SR(tmp_path / "i", tmp_path / "o", wide, tmp_path)) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert probe.current == 3  # 新上限 4: 新调用立即放行 (已在跑的 1 个不动), 排队的旧调用等下一次释放
        probe.release.set()
        await asyncio.gather(*first, *extra)
    assert run_module._gate.active == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_gate_cancelled_waiter_does_not_leak_slot() -> None:
    gate = _ConcurrencyGate()
    await gate.acquire(1)
    waiter = asyncio.create_task(gate.acquire(1))
    await asyncio.sleep(0.02)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    gate.release()
    await asyncio.wait_for(gate.acquire(1), timeout=LOAD_TOLERANT_TIMEOUT)
    assert gate.active == 1
