"""(fork) 翻译服务返回 404 (模型不存在) 是固定失败: 不重试, 翻译器冷却一段时间不再发请求."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import Language, MetadataField
from amane.llm.failures import TranslationFailureKind as K
from amane.llm.failures import classify_exception, collect_failures
from amane.llm.translator import LLMTranslator

T, F = Language.ZH_CN, MetadataField.TITLE
_TEXT = "Hello World, this is an English title"


class _HTTPError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _translator(status: int | None, calls: list[int]) -> LLMTranslator:
    def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if status is not None:
            raise _HTTPError(status)
        return ModelResponse(parts=[TextPart("你好, 世界")])

    return LLMTranslator(FunctionModel(respond), rate_limit=1000)


def test_404_is_classified_as_model_not_found() -> None:
    assert classify_exception(_HTTPError(404)) == (K.MODEL_NOT_FOUND, 404)
    assert classify_exception(_HTTPError(502)) == (K.HTTP_ERROR, 502)


@pytest.mark.asyncio
async def test_404_is_not_retried_and_cools_the_translator_down() -> None:
    calls: list[int] = []
    translator = _translator(404, calls)
    with collect_failures() as rec:
        assert await translator.translate(_TEXT, T, F) is None
        assert len(calls) == 1  # 固定失败: 不重试
        assert await translator.translate(_TEXT + " 2", T, F) is None
        assert len(calls) == 1  # 冷却期内不再发请求
    assert [(f.kind, f.status_code) for f in rec.failures] == [(K.MODEL_NOT_FOUND, 404)] * 2


@pytest.mark.asyncio
async def test_transient_errors_are_still_retried_once() -> None:
    calls: list[int] = []
    translator = _translator(502, calls)
    with collect_failures() as rec:
        assert await translator.translate(_TEXT, T, F) is None
    assert len(calls) == 2
    assert [(f.kind, f.status_code) for f in rec.failures] == [(K.HTTP_ERROR, 502)]
