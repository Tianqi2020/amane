"""JAVLIBRARY_WANT 任务: 测试模式开着时, 结果里标出「写外部账号不进测试模式记账」(审核 M7)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from structlog.testing import capture_logs

from amane.config import HotSettings
from amane.handlers import javlibrary_want
from amane.handlers.javlibrary_want import JavlibraryWantHandler, JavlibraryWantPayload
from amane.javlibrary_sync.want import WantReport

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Crawler:
    client = object()
    base_url = "https://example.test"


class _Factory:
    async def get(self, name: str) -> object:
        return _Crawler()


class _Executor:
    def __init__(self, *_: object, **__: object) -> None:
        self.report = WantReport(due=1, added=1)

    async def run(self) -> WantReport:
        return self.report


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(javlibrary_want, "Crawler", _Crawler)
    monkeypatch.setattr(javlibrary_want, "HttpGateway", lambda *a, **k: object())
    monkeypatch.setattr(javlibrary_want, "WantExecutor", _Executor)


def _handler(test_mode: bool) -> JavlibraryWantHandler:
    hot = HotSettings.model_validate({"test_mode": {"enabled": test_mode}})
    return JavlibraryWantHandler(cast("Any", SimpleNamespace()), hot, cast("Any", _Factory()))


async def test_result_and_log_are_marked_when_test_mode_is_on() -> None:
    handler = _handler(True)
    with capture_logs() as logs:
        result = await handler.handle(JavlibraryWantPayload())
    assert result.result is not None and result.result.test_mode is True
    assert any("not journaled" in str(entry["event"]) for entry in logs)
    failed = handler.failure_result(JavlibraryWantPayload())
    assert failed is not None and failed.test_mode is True


async def test_result_is_not_marked_when_test_mode_is_off() -> None:
    handler = _handler(False)
    with capture_logs() as logs:
        result = await handler.handle(JavlibraryWantPayload())
    assert result.result is not None and result.result.test_mode is False
    assert not any("not journaled" in str(entry["event"]) for entry in logs)
