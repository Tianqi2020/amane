"""翻译后端看守: 等条件满足再重试 (连不上 -> 软件起服务; 404 模型不存在 -> 核对环境重启 / 等模型出现); 闸合着时翻译器不发请求、重译与纯翻译任务留队."""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import Language, MetadataField, TaskType
from amane.llm.availability import Pause, TranslationGate
from amane.llm.failures import TranslationFailureKind as K
from amane.llm.failures import collect_failures
from amane.llm.local_service import model_in_list, parse_tag_names
from amane.llm.service_detect import configured_models_dir
from amane.llm.service_guard import BackendProbe, TranslationServiceGuard
from amane.llm.translator import LLMTranslator

T, F = Language.ZH_CN, MetadataField.TITLE
_TEXT = "Hello World, this is an English title"


class _FakeBackend:
    """可编排的后端: ``running`` / ``listed`` 随起 / 重启改变, 记录调用."""

    def __init__(
        self, *, running: bool, listed: bool | None, models_dir: str | None = "D:/models", managed: bool = True
    ):
        self.running, self.listed, self.models_dir, self.managed = running, listed, models_dir, managed
        self.active = True
        self.calls: list[str] = []
        self.after_start: tuple[bool, bool | None] = (True, True)
        self.after_restart: tuple[bool, bool | None] = (True, True)

    async def probe(self) -> BackendProbe:
        return BackendProbe(
            active=self.active,
            local=True,
            managed=self.managed,
            running=self.running,
            listed=self.listed if self.running else None,
            models_dir=self.models_dir,
        )

    async def start(self) -> bool:
        self.calls.append("start")
        self.running, self.listed = self.after_start
        return True

    async def restart(self) -> bool:
        self.calls.append("restart")
        self.running, self.listed = self.after_restart
        return True


def _guard(backend: _FakeBackend, gate: TranslationGate, **kw: Any) -> TranslationServiceGuard:
    guard = TranslationServiceGuard(backend, gate, poll_seconds=0.01, **kw)
    gate.supervised = True
    return guard


@pytest.mark.asyncio
async def test_unreachable_service_is_started_then_gate_opens() -> None:
    gate = TranslationGate()
    gate.supervised = True
    backend = _FakeBackend(running=False, listed=None)
    guard = _guard(backend, gate)
    gate.report(Pause.SERVICE_DOWN)
    await guard.check()
    assert backend.calls == ["start"]  # 带着模型目录起的: 不必再重启
    assert gate.reason is None


@pytest.mark.asyncio
async def test_unmanaged_service_is_not_started() -> None:
    gate = TranslationGate()
    gate.supervised = True
    backend = _FakeBackend(running=False, listed=None, managed=False)
    guard = _guard(backend, gate)
    gate.report(Pause.SERVICE_DOWN)
    await guard.check()
    assert backend.calls == []
    assert gate.reason is Pause.SERVICE_DOWN


@pytest.mark.asyncio
async def test_model_missing_restarts_once_with_models_dir_then_only_waits() -> None:
    gate = TranslationGate()
    gate.supervised = True
    backend = _FakeBackend(running=True, listed=False)
    backend.after_restart = (True, False)  # 重启后仍没有: 模型确实不在
    guard = _guard(backend, gate)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert backend.calls == ["restart"]
    assert gate.reason is Pause.MODEL_MISSING
    await guard.check()
    await guard.check()
    assert backend.calls == ["restart"]  # 不反复重启, 只等

    backend.listed = True  # 模型出现 (如用户拉了模型): 自动恢复
    await guard.check()
    assert gate.reason is None


@pytest.mark.asyncio
async def test_model_missing_without_models_dir_does_not_restart() -> None:
    gate = TranslationGate()
    gate.supervised = True
    backend = _FakeBackend(running=True, listed=False, models_dir=None)
    guard = _guard(backend, gate)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert backend.calls == []  # 没有模型目录可带, 重启也没用
    assert gate.reason is Pause.MODEL_MISSING


@pytest.mark.asyncio
async def test_wrong_env_service_is_restarted_and_model_listed() -> None:
    """12-15~19 的根因: 服务在缺模型目录的环境里起的, 模型列表是空的; 按正确环境重启后列出模型."""
    gate = TranslationGate()
    gate.supervised = True
    backend = _FakeBackend(running=True, listed=False)
    guard = _guard(backend, gate)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert backend.calls == ["restart"]
    assert gate.reason is None


@pytest.mark.asyncio
async def test_loop_sleeps_without_failures_and_wakes_on_report() -> None:
    gate = TranslationGate()
    backend = _FakeBackend(running=False, listed=None)
    guard = TranslationServiceGuard(backend, gate, poll_seconds=0.01)
    guard.start()
    try:
        await asyncio.sleep(0.05)
        assert backend.calls == []  # 没有失败就不动 (也不轮询)
        gate.report(Pause.SERVICE_DOWN)
        for _ in range(100):
            if gate.reason is None and backend.calls:
                break
            await asyncio.sleep(0.02)
        assert backend.calls == ["start"] and gate.reason is None
    finally:
        await guard.aclose()
    assert gate.supervised is False


def test_gate_without_supervisor_is_inert() -> None:
    gate = TranslationGate()
    gate.report(Pause.MODEL_MISSING)
    assert gate.reason is None and gate.held_task_types() == frozenset()


def test_gate_holds_translation_only_tasks_while_closed() -> None:
    gate = TranslationGate()
    gate.supervised = True
    gate.set(Pause.MODEL_MISSING)
    assert TaskType.ACTOR_OVERVIEW_TRANSLATE in gate.held_task_types()
    assert gate.since is not None
    gate.clear()
    assert gate.held_task_types() == frozenset() and gate.since is None


@pytest.mark.asyncio
async def test_translator_reports_404_and_stops_requesting_while_gate_is_closed() -> None:
    calls: list[int] = []

    class _Err(Exception):
        status_code = 404

    def respond(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
        calls.append(1)
        raise _Err

    gate = TranslationGate()
    gate.supervised = True
    translator = LLMTranslator(FunctionModel(respond), rate_limit=1000, gate=gate)
    with collect_failures() as rec:
        assert await translator.translate(_TEXT, T, F) is None
        assert gate.reason is Pause.MODEL_MISSING
        assert await translator.translate(_TEXT + " 2", T, F) is None
        assert len(calls) == 1  # 闸合着: 不再发请求
        gate.clear()
        # 开闸后 (模型回来了) 立刻恢复请求, 不等固定时长的冷却
        assert await translator.translate(_TEXT + " 3", T, F) is None
        assert len(calls) == 2
    assert [f.kind for f in rec.failures] == [K.MODEL_NOT_FOUND] * 3


@pytest.mark.asyncio
async def test_translator_reports_unreachable_after_retry() -> None:
    class ConnectError(Exception):
        pass

    def respond(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
        raise ConnectError

    gate = TranslationGate()
    gate.supervised = True
    translator = LLMTranslator(FunctionModel(respond), rate_limit=1000, gate=gate)
    with collect_failures() as rec:
        assert await translator.translate(_TEXT, T, F) is None
    assert gate.reason is Pause.SERVICE_DOWN
    assert [f.kind for f in rec.failures] == [K.UNREACHABLE]


@pytest.mark.asyncio
async def test_translator_success_when_gate_open() -> None:
    def respond(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("你好, 世界")])

    gate = TranslationGate()
    gate.supervised = True
    translator = LLMTranslator(FunctionModel(respond), rate_limit=1000, gate=gate)
    assert await translator.translate(_TEXT, T, F) == "你好, 世界"


def test_tags_parsing_and_model_match() -> None:
    names = parse_tag_names({"models": [{"name": "model-a:latest"}, {"model": "model-b:8b"}, "junk", {"name": ""}]})
    assert names == ["model-a:latest", "model-b:8b"]
    assert parse_tag_names({"error": "x"}) is None
    assert model_in_list("model-a", names) is True  # 不带标签 = :latest
    assert model_in_list("model-b:8b", names) is True
    assert model_in_list("model-c", names) is False
    assert model_in_list("model-a", []) is False  # 空列表 = 确实一个模型都没有
    assert model_in_list("model-a", None) is None


def test_configured_models_dir_reads_settings_then_environment() -> None:
    assert configured_models_dir({"OLLAMA_MODELS": "A"}, environ={"OLLAMA_MODELS": "B"}, user_env=lambda _n: "C") == "A"
    assert configured_models_dir({}, environ={"OLLAMA_MODELS": "B"}, user_env=lambda _n: "C") == "B"
    assert configured_models_dir({}, environ={}, user_env=lambda _n: "C") == "C"
    assert configured_models_dir({}, environ={}, user_env=lambda _n: None) is None


@pytest.mark.asyncio
async def test_repeated_start_failures_back_off() -> None:
    """服务起不来时, 两次起进程的间隔逐次拉长到上限, 起来之后清零."""

    class _Dead(_FakeBackend):
        async def start(self) -> bool:
            self.calls.append("start")
            return False

    now = 0.0
    gate = TranslationGate()
    gate.supervised = True
    backend = _Dead(running=False, listed=None)
    guard = TranslationServiceGuard(backend, gate, poll_seconds=30, unmanaged_retry_seconds=240, clock=lambda: now)
    gate.report(Pause.SERVICE_DOWN)
    tried: list[float] = []
    for step in range(40):
        now = step * 30.0
        before = len(backend.calls)
        await guard.check()
        if len(backend.calls) > before:
            tried.append(now)
    assert [b - a for a, b in itertools.pairwise(tried)][:5] == [30, 60, 120, 240, 240]

    backend.running, backend.listed = True, True
    now += 30
    await guard.check()
    assert gate.reason is None
    backend.running = False
    before = len(backend.calls)
    gate.report(Pause.SERVICE_DOWN)
    await guard.check()
    assert len(backend.calls) == before + 1  # 清零: 马上再起


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class _External:
    """软件不管起停的服务; ``local`` 为假即远程 (看不到状态)."""

    def __init__(self, *, local: bool = True, listed: bool | None = True) -> None:
        self.local, self.listed, self.running, self.config = local, listed, True, "a"

    async def probe(self) -> BackendProbe:
        return BackendProbe(
            active=True,
            local=self.local,
            managed=False,
            running=self.running,
            listed=self.listed,
            models_dir=None,
            config=self.config,
        )

    async def start(self) -> bool:
        raise AssertionError("不归软件管理")

    restart = start


def _external_guard(backend: _External) -> tuple[TranslationServiceGuard, TranslationGate, _Clock]:
    gate, clock = TranslationGate(), _Clock()
    gate.supervised = True
    return (
        TranslationServiceGuard(backend, gate, poll_seconds=15, unmanaged_retry_seconds=600, clock=clock),
        gate,
        clock,
    )


@pytest.mark.asyncio
async def test_external_local_service_reopens_as_soon_as_model_is_listed() -> None:
    backend = _External(listed=False)
    guard, gate, clock = _external_guard(backend)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert gate.reason is Pause.MODEL_MISSING
    backend.listed, clock.now = True, clock.now + 15
    await guard.check()
    assert gate.reason is None


@pytest.mark.asyncio
async def test_misleading_probe_falls_back_to_interval_retry() -> None:
    """列表说有、请求仍失败: 开一次闸马上又合上后, 只按间隔试, 不来回开合."""
    backend = _External()
    guard, gate, clock = _external_guard(backend)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert gate.reason is None
    clock.now += 5
    gate.report(Pause.MODEL_MISSING)
    for _ in range(3):
        clock.now += 15
        await guard.check()
        assert gate.reason is Pause.MODEL_MISSING
    clock.now += 600
    await guard.check()
    assert gate.reason is None


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.asyncio
async def test_changed_settings_reopen_the_gate(local: bool) -> None:
    backend = _External(local=local, listed=False if local else None)
    guard, gate, clock = _external_guard(backend)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert gate.reason is Pause.MODEL_MISSING
    backend.config, clock.now = "b", clock.now + 15
    await guard.check()
    assert gate.reason is None
