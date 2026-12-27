"""(fork) 数据管理扫描: 同时来的相同请求共用一次; 取消不连累别人; 清除之后重扫; 不缓存结果."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest

from amane.app.backup_janitor import watch_backup_cleanup
from amane.app.data_usage import DataUsagePart, clear_data_usage, shared_data_usage
from amane.enums import Language, MetadataField
from amane.llm.cache import TranslationCache

if TYPE_CHECKING:
    from pathlib import Path


class Scans:
    """代替真正的扫描: 每次调用停住, 放行后返回自己的序号."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[bool] = []
        self.parts: list[object] = []
        self.cancelled = 0
        self.gate = asyncio.Event()
        monkeypatch.setattr("amane.app.data_usage.scan.scan_data_usage", self.scan)

    async def scan(self, _runtime: Any, *, include_libraries: bool, part: object = None) -> int:
        self.calls.append(include_libraries)
        self.parts.append(part)
        number = len(self.calls)
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return number


def _runtime(**extra: Any) -> Any:
    return cast("Any", SimpleNamespace(data_usage_scans={}, **extra))


def _request(runtime: Any, include_libraries: bool = False) -> asyncio.Task[Any]:
    return asyncio.create_task(shared_data_usage(runtime, include_libraries=include_libraries))


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_scan_and_nothing_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    runtime = _runtime()
    first, second, libraries = _request(runtime), _request(runtime), _request(runtime, True)
    await _settle()
    assert scans.calls == [False, True]
    scans.gate.set()
    assert await asyncio.gather(first, second, libraries) == [1, 1, 2]
    assert runtime.data_usage_scans == {}
    assert await _request(runtime) == 3


@pytest.mark.asyncio
async def test_cancelling_one_request_keeps_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    runtime = _runtime()
    first, second = _request(runtime), _request(runtime)
    await _settle()
    first.cancel()
    await _settle()
    assert scans.cancelled == 0
    scans.gate.set()
    assert await second == 1
    assert first.cancelled()


@pytest.mark.asyncio
async def test_cancelling_every_request_cancels_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    runtime = _runtime()
    only = _request(runtime)
    await _settle()
    only.cancel()
    await _settle()
    assert scans.cancelled == 1
    assert runtime.data_usage_scans == {}


@pytest.mark.asyncio
async def test_request_after_clear_does_not_join_earlier_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, "sys", "你好", "m")

    async def record(_path: Path) -> None:
        return None

    runtime = _runtime(
        running_task_count=0,
        translation_cache=cache,
        config=SimpleNamespace(cold=SimpleNamespace(data_dir=tmp_path, log_dir=tmp_path / "logs")),
        repo=SimpleNamespace(record_translation_clear=record),
    )
    before = _request(runtime)
    await _settle()
    await clear_data_usage(runtime, ["data_dir/translation_cache"], confirm_lossy=True)
    after = _request(runtime)
    await _settle()
    assert len(scans.calls) == 2
    scans.gate.set()
    assert await asyncio.gather(before, after) == [1, 2]
    await cache.close()


@pytest.mark.asyncio
async def test_failed_shared_scan_reaches_every_waiter_and_the_next_request_rescans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    calls = 0

    async def scan(_runtime: Any, *, include_libraries: bool, part: object = None) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
            raise RuntimeError("scan failed")
        return calls

    monkeypatch.setattr("amane.app.data_usage.scan.scan_data_usage", scan)
    runtime = _runtime()
    first, second = _request(runtime), _request(runtime)
    await _settle()
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert [str(r) for r in results] == ["scan failed", "scan failed"]
    assert all(isinstance(r, RuntimeError) for r in results)
    assert runtime.data_usage_scans == {}
    assert await _request(runtime) == 2


@pytest.mark.asyncio
async def test_backup_cleanup_finishing_drops_the_earlier_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    runtime = _runtime()
    listeners: list[Any] = []
    runner = cast("Any", SimpleNamespace(listen=listeners.append))
    watch_backup_cleanup(runner, cast("Any", MagicMock()), runtime.data_usage_scans.clear)
    before = _request(runtime)
    await _settle()
    listeners[0](SimpleNamespace(skipped=None, warnings=[]))  # 清理线程跑完时调
    await _settle()
    after = _request(runtime)
    await _settle()
    assert len(scans.calls) == 2
    scans.gate.set()
    assert await asyncio.gather(before, after) == [1, 2]


@pytest.mark.asyncio
async def test_each_part_is_shared_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    scans = Scans(monkeypatch)
    runtime = _runtime()

    def ask(part: DataUsagePart) -> asyncio.Task[Any]:
        return asyncio.create_task(shared_data_usage(runtime, include_libraries=False, part=part))

    requests = [ask(DataUsagePart.SMALL), ask(DataUsagePart.RESOURCES), ask(DataUsagePart.SMALL)]
    await _settle()
    assert scans.parts == [DataUsagePart.SMALL, DataUsagePart.RESOURCES]
    scans.gate.set()
    assert await asyncio.gather(*requests) == [1, 2, 1]
    assert runtime.data_usage_scans == {}
