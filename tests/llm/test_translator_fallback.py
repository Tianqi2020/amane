"""(fork) 翻译的备用型号: 主用拒答或出错时用同样的提示词问备用; 备用救回来的不记失败, 记录写实际作答的型号."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import ApiType, Language, MetadataField
from amane.llm import TranslationCache, build_translator
from amane.llm.failures import TranslationFailureKind as K
from amane.llm.failures import collect_failures
from amane.llm.fallback import FailureCause, FallbackEvent, collect_fallbacks
from amane.llm.translation_log import translation_log
from amane.llm.translator import Backup, LLMTranslator, answering_models, asking_backup

T, F = Language.ZH_CN, MetadataField.TITLE
TEXT = "Hello World, this is a rather long English title about nothing"
REFUSAL = "抱歉，我无法翻译这段内容。"
GOOD = "你好, 世界, 这是一个相当长却什么也没说的英文标题"

Reply = str | Exception | ModelResponse


class _HTTPError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _model(name: str, reply: Reply, calls: list[tuple[str, str, str]]) -> FunctionModel:
    def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        [request] = messages  # 单轮请求, 不带上一次的回答
        assert isinstance(request, ModelRequest)
        system = "".join(p.content for p in request.parts if isinstance(p, SystemPromptPart))
        user = "".join(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        calls.append((name, system, user))
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, ModelResponse) else ModelResponse(parts=[TextPart(reply)])

    return FunctionModel(respond, model_name=name)


def _translator(
    primary: Reply,
    backup: Reply = GOOD,
    *,
    cache: TranslationCache | None = None,
    local_service: bool = False,
    sink: Callable[[FallbackEvent], None] | None = None,
) -> tuple[LLMTranslator, list[tuple[str, str, str]]]:
    calls: list[tuple[str, str, str]] = []

    async def on_fallback(event: FallbackEvent) -> None:
        if sink is not None:
            sink(event)

    translator = LLMTranslator(
        _model("main", primary, calls),
        cache,
        rate_limit=1000,
        backup=Backup(_model("spare", backup, calls), "spare"),
        local_service=local_service,
        on_fallback=on_fallback,
    )
    return translator, calls


def _asked(calls: list[tuple[str, str, str]]) -> list[str]:
    return [name for name, _, _ in calls]


@pytest.mark.asyncio
async def test_refusal_goes_straight_to_backup_with_the_very_same_request() -> None:
    events: list[FallbackEvent] = []
    translator, calls = _translator(REFUSAL, sink=events.append)
    with collect_failures() as failures, collect_fallbacks() as fallbacks, translation_log() as log:
        assert await translator.translate(TEXT, T, F) == GOOD
    assert _asked(calls) == ["main", "spare"]  # 拒答不做同型号重试
    assert calls[0][1:] == calls[1][1:]
    assert failures.failures == [] and failures.successes == 1
    assert (log[0].model, log[0].fallback_from) == ("spare", "main")
    assert fallbacks.summary() == "改用备用型号 1 次（成功 1 次）"
    [event] = events
    assert event.failure is not None and event.failure.cause is FailureCause.REFUSAL
    assert (event.primary, event.backup_model, event.rescued) == ("main", "spare", True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "primary_calls"),
    [
        (ModelResponse(parts=[TextPart("半句")], finish_reason="content_filter"), 1),
        (ModelResponse(parts=[TextPart("半句")], finish_reason="length"), 1),
        (ModelResponse(parts=[TextPart("")]), 1),
        (_HTTPError(404), 1),
        (_HTTPError(502), 2),
        (_HTTPError(529), 2),
        (TimeoutError(), 2),
        (TEXT, 2),  # 原样吐回: 先走完问法链
    ],
)
async def test_causes_that_switch(primary: Reply, primary_calls: int) -> None:
    translator, calls = _translator(primary)
    with collect_failures() as failures:
        assert await translator.translate(TEXT, T, F) == GOOD
    assert _asked(calls) == ["main"] * primary_calls + ["spare"]
    assert calls[0][1:] == calls[-1][1:]  # 备用的问法与主用第一次逐字相同
    assert failures.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "local", "kind"),
    [
        (_HTTPError(429), False, K.HTTP_ERROR),
        (_HTTPError(401), False, K.HTTP_ERROR),
        (ConnectionError(), False, K.UNREACHABLE),
        (_HTTPError(404), True, K.MODEL_NOT_FOUND),  # E-15: 本机服务等模型起来
    ],
)
async def test_causes_that_keep_the_primary(primary: Exception, local: bool, kind: K) -> None:
    translator, calls = _translator(primary, local_service=local)
    with collect_failures() as failures, collect_fallbacks() as fallbacks:
        assert await translator.translate(TEXT, T, F) is None
    assert set(_asked(calls)) == {"main"}
    assert [f.kind for f in failures.failures] == [kind]
    assert fallbacks.events == []


@pytest.mark.asyncio
async def test_both_failing_records_the_backups_failure_once() -> None:
    translator, calls = _translator(REFUSAL, _HTTPError(502))
    with collect_failures() as failures, collect_fallbacks() as fallbacks:
        assert await translator.translate(TEXT, T, F) is None
    assert _asked(calls) == ["main", "spare", "spare"]
    assert [(f.kind, f.status_code) for f in failures.failures] == [(K.HTTP_ERROR, 502)]
    assert fallbacks.summary() == "改用备用型号 1 次（成功 0 次）"


@pytest.mark.asyncio
async def test_missing_remote_model_is_skipped_during_cooldown() -> None:
    translator, calls = _translator(_HTTPError(404))
    assert await translator.translate(TEXT, T, F) == GOOD
    assert await translator.translate(TEXT + " again", T, F) == GOOD
    assert _asked(calls) == ["main", "spare", "spare"]


@pytest.mark.asyncio
async def test_backup_answer_is_cached_under_the_backup_and_reused(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    translator, calls = _translator(REFUSAL, cache=cache)
    assert await translator.translate(TEXT, T, F) == GOOD
    with translation_log() as log:
        assert await translator.translate(TEXT, T, F) == GOOD
    assert _asked(calls) == ["main", "spare"]  # 下次直接复用, 不再问主用
    assert (log[0].model, log[0].fallback_from, log[0].cache_hit) == ("spare", "main", True)
    await translator.remember(TEXT, T, F, GOOD)  # 回写同一份译文不改来历
    [row] = await cache.candidates(TEXT, T, F)
    assert (row.model, row.fallback_from) == ("spare", "main")
    await cache.close()
    conn = sqlite3.connect(tmp_path / "translations.db")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(translations)")}
    conn.close()
    assert "fallback_from" not in columns  # 旧版代码按列集合认表, 加列会让退回旧版时整库重译


@pytest.mark.asyncio
async def test_overview_and_name_report_the_answering_model() -> None:
    translator, _ = _translator(REFUSAL)
    with answering_models() as answered:
        assert await translator.translate_overview(TEXT, T) == GOOD
        assert await translator.translate_name("Some Studio", T, MetadataField.STUDIO) == GOOD
    assert answered == ["spare", "spare"]


@pytest.mark.asyncio
async def test_asking_backup_skips_the_primary() -> None:
    translator, calls = _translator("主用译文")
    with asking_backup():
        assert await translator.translate(TEXT, T, F) == GOOD
    assert _asked(calls) == ["spare"]


@pytest.mark.parametrize(
    ("model", "fallback", "expected"),
    [
        ("claude-opus-5-6", "auto", True),
        ("claude-opus-5-6", "", False),
        ("claude-opus-5-6", "claude-opus-5-6", False),
        ("sakura", "auto", False),
        ("sakura", "other-model", True),
    ],
)
def test_build_translator_picks_the_backup(model: str, fallback: str, expected: bool) -> None:
    translator = build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key="k",
        base_url="https://api.example/v1",
        model=model,
        rate_limit=2.0,
        fallback_model=fallback,
    )
    assert translator is not None
    assert translator.has_backup(TEXT) is expected
