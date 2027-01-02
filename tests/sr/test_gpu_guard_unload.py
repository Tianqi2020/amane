"""(fork) 卸载翻译模型后要确认它真的不在显存里了, 查不到状态不当空闲 (用户 12-10)."""

from datetime import datetime, timedelta
from typing import Any

import httpx2
import pytest

from amane.config import HotSettings
from amane.db.repository import Repository
from amane.enums import TaskType
from amane.sr import gpu_guard
from amane.sr.gpu_guard import GpuGate, GuardState, HttpOllamaApi, clear_gpu


class _Ollama:
    """``lingers``: 卸载请求之后还要查几次才消失; ``after``: 卸载之后 ``loaded_models`` 改答这个 (None = 查不到)."""

    def __init__(self, lingers: int = 0, *, lost: bool = False) -> None:
        self.lingers, self.lost, self.asked = lingers, lost, False

    async def loaded_models(self) -> list[str] | None:
        if not self.asked:
            return ["m"]
        if self.lost:
            return None
        self.lingers -= 1
        return ["m"] if self.lingers >= 0 else []

    async def unload(self, model: str) -> None:
        self.asked = True


async def _idle() -> bool:
    return False


async def _no_sleep(seconds: float) -> None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("lingers", [0, 3])
async def test_free_only_after_model_is_gone(lingers: int) -> None:
    outcome = await clear_gpu(_Ollama(lingers), _idle, sleep=_no_sleep)
    assert (outcome.state, outcome.unloaded, outcome.detail) == (GuardState.FREE, ["m"], None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ollama", "reason"), [(_Ollama(10_000), "仍在显存里"), (_Ollama(lost=True), "查不到")], ids=["stays", "lost"]
)
async def test_unconfirmed_unload_is_busy(ollama: _Ollama, reason: str) -> None:
    outcome = await clear_gpu(ollama, _idle, sleep=_no_sleep)
    assert outcome.state is GuardState.BUSY
    assert outcome.detail is not None and reason in outcome.detail


def _transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx2.AsyncClient
    monkeypatch.setattr(gpu_guard.httpx2, "AsyncClient", lambda **kwargs: real(transport=httpx2.MockTransport(handler)))


@pytest.mark.asyncio
async def test_rejected_unload_request_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/ps":
            return httpx2.Response(200, json={"models": [{"name": "m"}]})
        return httpx2.Response(500)

    _transport(monkeypatch, handler)
    outcome = await clear_gpu(HttpOllamaApi("http://127.0.0.1:11434/v1"), _idle, sleep=_no_sleep)
    assert outcome.state is GuardState.BUSY and outcome.unloaded == []


def _refuse(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("refused", request=request)


def _hang(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout("timed out", request=request)


def _broken(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(500)


def _not_ollama(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(404)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "base_url", "expected"),
    [
        (_hang, "http://127.0.0.1:11434/v1", "gpu_busy"),
        (_broken, "http://127.0.0.1:11434/v1", "gpu_busy"),
        (_refuse, "http://127.0.0.1:11434/v1", None),  # 没有程序在听: Ollama 没开, 不占显存
        (_hang, "https://api.example/v1", None),  # 翻译不在本机: 与本机显卡无关
        (_not_ollama, "http://127.0.0.1:8080/v1", None),  # 答了但不是 Ollama
    ],
    ids=["local_timeout", "local_error", "local_not_running", "remote_timeout", "not_ollama"],
)
async def test_unknown_local_state_is_not_free(
    monkeypatch: pytest.MonkeyPatch, handler: Any, base_url: str, expected: str | None
) -> None:
    _transport(monkeypatch, handler)
    config = HotSettings()
    config.llm.enabled = True
    config.llm.base_url = base_url
    config.worker.concurrency = 1
    gate = GpuGate(config, repo=None)  # pyright: ignore[reportArgumentType]
    assert await gate.wait(datetime.now().astimezone() + timedelta(hours=1), []) == expected
    assert (gate.busy_detail is not None) is (expected is not None)


@pytest.mark.asyncio
async def test_queued_tasks_of_held_types_do_not_keep_the_gpu_busy(repo: Repository) -> None:
    """(Q556) 暂缓的类型 (如一直挂着的整理) 排队任务等的是放行, 不占 GPU."""
    await repo.create_task(TaskType.ORGANIZE, {"library_id": 1})
    held = HotSettings.model_validate({"worker": {"held_types": ["organize"]}})
    assert not await GpuGate(held, repo).translation_busy()
    assert await GpuGate(HotSettings.model_validate({"worker": {"held_types": []}}), repo).translation_busy()
