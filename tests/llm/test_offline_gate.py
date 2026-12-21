"""模型闸门 (``llm/offline.py``): 离线重算里不允许发模型请求, 留存的答复照常复用, 需要模型的步骤只记下名字."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from itertools import pairwise
from pathlib import Path

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.reconcile import FieldComparison, compare_field
from amane.enums import Language, MetadataField
from amane.llm import LLMTranslator, TranslationCache, offline
from amane.llm.adjudicator import OFFLINE_FAILURE, LLMAdjudicator, is_failure_reason
from amane.llm.rulings import CallSignature, RulingStore
from amane.llm.shared_slots import SharedModelSlots

F = MetadataField
JA_TITLE = "テスト題名の作品"
CONFLICTS: list[FieldComparison] = [compare_field(F.TITLE, "中文标题", "日本語タイトル")]


class _Counting:
    def __init__(self, text: str = "译文") -> None:
        self.calls = 0
        self.text = text

    def model(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            return ModelResponse(parts=[TextPart(self.text)])

        return FunctionModel(respond)


@pytest_asyncio.fixture
async def cache(tmp_path: Path) -> AsyncIterator[TranslationCache]:
    c = TranslationCache(tmp_path / "trans.db")
    yield c
    await c.close()


def test_check_is_a_noop_without_gate_or_when_calls_allowed() -> None:
    offline.check("anything")
    with offline.offline_gate(offline.OfflineGate(allow_calls=True)) as gate:
        offline.check("anything")
        assert gate.needs_model == []
        assert not offline.blocking()
    assert offline.current_gate() is None


def test_check_records_label_once_and_raises() -> None:
    with offline.offline_gate(offline.OfflineGate()) as gate:
        assert offline.blocking()
        for _ in range(2):
            with pytest.raises(offline.ModelCallSkipped):
                offline.check("translate:title")
    assert gate.needs_model == ["translate:title"]
    assert offline.current_gate() is None  # 离开上下文即还原


@pytest.mark.asyncio
async def test_translator_blocked_gate_never_calls_model_and_notes_field(cache: TranslationCache) -> None:
    counting = _Counting()
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    with offline.offline_gate(offline.OfflineGate()) as gate:
        assert await translator.translate(JA_TITLE, Language.ZH_CN, F.TITLE) is None
    assert counting.calls == 0
    assert gate.needs_model == ["translate:title"]


@pytest.mark.asyncio
async def test_translator_cache_hit_is_not_needs_model(cache: TranslationCache) -> None:
    counting = _Counting("译文标题")
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    assert await translator.translate(JA_TITLE, Language.ZH_CN, F.TITLE) == "译文标题"  # 先在线译一次, 写进缓存
    assert counting.calls == 1
    with offline.offline_gate(offline.OfflineGate()) as gate:
        assert await translator.translate(JA_TITLE, Language.ZH_CN, F.TITLE) == "译文标题"
    assert counting.calls == 1
    assert gate.needs_model == []


@pytest.mark.asyncio
async def test_translator_allowed_gate_calls_model(cache: TranslationCache) -> None:
    counting = _Counting("译文标题")
    translator = LLMTranslator(counting.model(), cache, rate_limit=1000)
    with offline.offline_gate(offline.OfflineGate(allow_calls=True)) as gate:
        assert await translator.translate(JA_TITLE, Language.ZH_CN, F.TITLE) == "译文标题"
    assert counting.calls == 1
    assert gate.needs_model == []


@pytest.mark.asyncio
async def test_translator_remember_is_read_only_under_gate(cache: TranslationCache) -> None:
    translator = LLMTranslator(_Counting().model(), cache, rate_limit=1000)
    with offline.offline_gate(offline.OfflineGate()):
        await translator.remember(JA_TITLE, Language.ZH_CN, F.PLOT, "不该写进缓存")
    system, _ = translator._field_system(JA_TITLE, Language.ZH_CN, F.PLOT, ())
    assert await cache.get(JA_TITLE, Language.ZH_CN, F.PLOT, system, translator.model_name) is None


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[RulingStore]:
    s = RulingStore(tmp_path / "llm_rulings.db")
    yield s
    await s.close()


def _adjudicator(counting: _Counting, store: RulingStore | None) -> LLMAdjudicator:
    adjudicator = LLMAdjudicator(counting.model(), rate_limit=1000)
    adjudicator.keep_rulings(store, CallSignature(model="claude_cli/opus"))
    return adjudicator


ANSWER = '{"rulings": [{"field": "title", "choice": "nfo", "confidence": 0.9}]}'


@pytest.mark.asyncio
async def test_adjudicator_reuses_kept_answer_but_does_not_ask_when_missing(store: RulingStore) -> None:
    counting = _Counting(ANSWER)
    adjudicator = _adjudicator(counting, store)
    other = [compare_field(F.TITLE, "另一个标题", "別の題名")]
    assert (await adjudicator.try_adjudicate("ABC-123", CONFLICTS)) is not None  # 在线问一次并留存
    assert counting.calls == 1
    with offline.offline_gate(offline.OfflineGate()) as gate:
        reused = await adjudicator.try_adjudicate("ABC-123", CONFLICTS)  # 留存命中: 不算需要模型
        assert reused is not None
        assert gate.needs_model == []
        missing = await adjudicator.try_adjudicate("ABC-123", other)  # 留存没有: 不发请求, 记下
        assert missing is None
    assert counting.calls == 1
    assert gate.needs_model == ["adjudicate:title"]
    assert is_failure_reason(OFFLINE_FAILURE) or OFFLINE_FAILURE  # 失败类别是可读的中文说明


@pytest.mark.asyncio
async def test_adjudicator_without_store_is_gated_too() -> None:
    counting = _Counting(ANSWER)
    adjudicator = _adjudicator(counting, None)
    with offline.offline_gate(offline.OfflineGate()) as gate:
        assert await adjudicator.try_adjudicate("ABC-123", CONFLICTS) is None
    assert counting.calls == 0
    assert gate.needs_model == ["adjudicate:title"]


@pytest.mark.parametrize(
    ("gate", "expected_peak"),
    [
        (None, 3),
        (offline.OfflineGate(allow_calls=True), 3),
        (offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=1, cli=2)), 1),
        (offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=2, cli=1)), 2),
    ],
    ids=["没有闸门: 不限", "闸门不带名额: 不限", "名额 1: 一个一个来", "名额 2: 最多两个"],
)
@pytest.mark.asyncio
async def test_shared_slot_limits_only_when_the_gate_carries_slots(
    gate: offline.OfflineGate | None, expected_peak: int
) -> None:
    """(fork) ``shared_slot`` 只在闸门带跨进程名额 (重算子进程) 时限并发; 普通刮削与本进程重算什么也不做. 被占满时取消不会漏掉名额."""
    running = peak = 0

    async def call() -> None:
        nonlocal running, peak
        async with offline.shared_slot("llm"):
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0.03)
            finally:
                running -= 1

    async def all_calls() -> None:
        await asyncio.gather(*(call() for _ in range(3)))

    if gate is None:
        await all_calls()
    else:
        with offline.offline_gate(gate):
            await all_calls()
            if gate.slots is not None:  # 等名额时被取消: 名额不丢, 之后照样拿得到
                async with offline.shared_slot("llm"):
                    blocked = [asyncio.create_task(call()) for _ in range(3)]
                    await asyncio.sleep(0.05)
                    for task in blocked:
                        task.cancel()
                    await asyncio.gather(*blocked, return_exceptions=True)
                await asyncio.wait_for(all_calls(), 2)
    assert peak == expected_peak


@pytest.mark.parametrize(
    ("gate", "interval", "min_gap"),
    [
        (None, 0.05, 0.0),
        (offline.OfflineGate(allow_calls=True), 0.05, 0.0),
        (offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=3, cli=1)), 0.05, 0.045),
        (offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=3, cli=1)), 0.0, 0.0),
    ],
    ids=["没有闸门: 不错开", "闸门不带共享状态: 不错开", "带共享状态: 按间隔错开", "间隔 0: 不错开"],
)
@pytest.mark.asyncio
async def test_shared_slot_paces_request_starts_only_with_shared_state(
    gate: offline.OfflineGate | None, interval: float, min_gap: float
) -> None:
    """(fork) 带跨进程状态时同一客户端的发起按它的限速间隔错开 (名额够也一样); 其余情况什么也不做, 由客户端自己的限速器管."""
    starts: list[float] = []

    async def call() -> None:
        async with offline.shared_slot("llm", "translate", interval):
            starts.append(time.monotonic())

    async def all_calls() -> None:
        await asyncio.gather(*(call() for _ in range(3)))

    if gate is None:
        await all_calls()
    else:
        with offline.offline_gate(gate):
            await all_calls()
    gaps = [b - a for a, b in pairwise(starts)]
    assert len(starts) == 3
    if min_gap:
        assert min(gaps) >= min_gap
    else:
        assert max(gaps) < 0.04


@pytest.mark.parametrize(
    ("gate", "second", "overlap"),
    [
        # 重算子进程里: 同一个键排队 (后一个等前一个出来), 不同的键各走各的条
        (
            offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=1, cli=1)),
            "女子校生/女子高生",
            False,
        ),
        (offline.OfflineGate(allow_calls=True, slots=SharedModelSlots.create(llm=1, cli=1)), "強制/強姦", True),
        # 没有共享名额 (普通刮削、本进程重算): 什么也不做, 进程内的排队由调用方的锁管
        (offline.OfflineGate(allow_calls=True), "女子校生/女子高生", True),
        (None, "女子校生/女子高生", True),
    ],
)
@pytest.mark.asyncio
async def test_ask_once_queues_the_same_key_only_across_worker_processes(
    gate: offline.OfflineGate | None, second: str, overlap: bool
) -> None:
    if gate is not None and gate.slots is not None:
        slots = gate.slots
        assert slots.once_lock("女子校生/女子高生") is slots.once_lock("女子校生/女子高生")
        assert slots.once_lock("強制/強姦") is not slots.once_lock("女子校生/女子高生")
    inside: list[str] = []
    seen: list[int] = []

    async def ask(key: str) -> None:
        async with offline.ask_once(key):
            inside.append(key)
            seen.append(len(inside))
            await asyncio.sleep(0.05)
            inside.remove(key)

    async def run() -> None:
        await asyncio.gather(ask("女子校生/女子高生"), ask(second))

    if gate is None:
        await run()
    else:
        with offline.offline_gate(gate):
            await run()
    assert (max(seen) == 2) is overlap
