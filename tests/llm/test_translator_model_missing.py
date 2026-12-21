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


def test_endpoint_category_tells_a_misconfigured_path_from_a_missing_model() -> None:
    """404 记成「模型不存在」时日志带地址类别 (只有类别, 不含主机名 / 端口): 区分模型名不对与地址路径配错."""
    from amane.llm.failures import endpoint_category

    assert endpoint_category("http://localhost:11434/v1") == "loopback:v1"
    assert endpoint_category("http://127.0.0.1:8000") == "loopback:root"
    assert endpoint_category("http://192.168.1.5:8000/v1/") == "private:v1"
    assert endpoint_category("https://api.example.com/v1") == "remote:v1"
    assert endpoint_category("https://api.example.com/openai/api") == "remote:other"
    assert endpoint_category("http://nas:9000") == "named:root"
    assert endpoint_category("") == "unset:root"
    assert endpoint_category(None) == "unset:root"


@pytest.mark.asyncio
async def test_missing_english_model_does_not_cool_down_the_main_model() -> None:
    """(fork) 冷却按模型分开: 英译模型不存在 (404) 时英文原文不再白问, 日文原文照样送主模型."""
    english_calls: list[int] = []
    main_calls: list[int] = []

    def missing(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        english_calls.append(1)
        raise _HTTPError(404)

    def main(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        main_calls.append(1)
        return ModelResponse(parts=[TextPart("你好, 世界")])

    translator = LLMTranslator(
        FunctionModel(main, model_name="main"), rate_limit=1000, english_model=FunctionModel(missing, model_name="en")
    )
    assert await translator.translate(_TEXT, T, F) is None
    assert await translator.translate(_TEXT + " 2", T, F) is None
    assert await translator.translate("こんにちは世界", T, F) == "你好, 世界"
    assert (len(english_calls), len(main_calls)) == (1, 1)
