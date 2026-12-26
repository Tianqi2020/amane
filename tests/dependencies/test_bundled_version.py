"""(fork) 浏览器引擎的版本: 在线程里读, 读到后本进程内不再读 (Q248)."""

from __future__ import annotations

import threading
from importlib.metadata import PackageNotFoundError
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.dependencies.base import Context, DependencyState
from amane.dependencies.items import bundled
from amane.dependencies.records import RecordBook
from amane.enums import BrowserBackendName
from tests.dependencies.fakes import Site

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_version_read_once_off_the_event_loop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[int] = []
    installed = False

    def fake(name: str) -> str:
        calls.append(threading.get_ident())
        if not installed:
            raise PackageNotFoundError(name)
        return "1.2.3"

    monkeypatch.setattr(bundled, "version", fake)
    hot = HotSettings()
    engine = bundled.BrowserEngine(
        Context(lambda: hot, tmp_path, Site(), RecordBook(tmp_path)), BrowserBackendName.PATCHRIGHT
    )

    assert (await engine.probe()).state is DependencyState.MISSING
    installed = True  # 没装时不记, 装上后能看到
    assert (await engine.probe()).version == "1.2.3"
    assert (await engine.probe()).version == "1.2.3"

    assert len(calls) == 2
    assert threading.get_ident() not in calls
