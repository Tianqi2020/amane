"""RC1 G0809-18: 本机翻译服务起不来时, 守护每 30 秒起一次进程, 没有退避.

前提: 服务交给软件管理但起不来 (程序一启动就退出, 例如配置错误或端口环境不对). 用假后端, 不起进程; 守护的 ``sleep`` 换成记录时长.
断言: 连续起不来时, 两次尝试之间的间隔要拉长.
"""

import asyncio
from types import SimpleNamespace

import pytest

from amane.llm import service_guard
from amane.llm.availability import Pause, TranslationGate
from tests.llm.test_service_guard import _FakeBackend, _guard


class _Dead(_FakeBackend):
    async def start(self) -> bool:
        self.calls.append("start")
        return False


@pytest.mark.asyncio
async def test_repeated_start_failures_back_off(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    done = asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) >= 20:
            done.set()
            await asyncio.Event().wait()
        await real_sleep(0)

    fake = SimpleNamespace(
        sleep=sleep, CancelledError=asyncio.CancelledError, create_task=asyncio.create_task, Event=asyncio.Event
    )
    monkeypatch.setattr(service_guard, "asyncio", fake)

    gate = TranslationGate()
    backend = _Dead(running=False, listed=None)
    guard = _guard(backend, gate)
    guard._poll = service_guard.POLL_SECONDS
    guard.start()
    gate.report(Pause.SERVICE_DOWN)
    try:
        await asyncio.wait_for(done.wait(), timeout=10)
    finally:
        await guard.aclose()

    assert backend.calls.count("start") >= 20
    assert waits[-1] > waits[0], f"试了 {backend.calls.count('start')} 次, 间隔一直是 {set(waits)} 秒"
