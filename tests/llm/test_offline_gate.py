"""模型闸门 (``llm/offline.py``): 离线重算里不允许发模型请求, 留存的答复照常复用, 需要模型的步骤只记下名字."""

from __future__ import annotations

from collections.abc import AsyncIterator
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
