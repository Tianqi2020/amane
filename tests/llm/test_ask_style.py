"""(fork) sakura 系模型译日文简介的问法: 先用官方格式, 不合格换另一种, 之后轮着来; 别的模型、字段与自定义提示词不受影响."""

from collections.abc import AsyncIterator, Mapping
from pathlib import Path

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import Language, MetadataField
from amane.llm.ask_style import AskRequest, next_request, sakura_requests
from amane.llm.cache import TranslationCache
from amane.llm.term_guard import PLACEHOLDER_NOTE
from amane.llm.translator import LLMTranslator, build_retry_prompts, build_system_prompt

ZH = Language.ZH_CN
PLOT = MetadataField.PLOT
SRC = "⟦T1⟧は温泉旅館で夫の上司と再会し、忘れられない一夜を過ごす。"
GOOD = "⟦T1⟧在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。"
CONFIGURED = "configured"
BARE = "bare"
OFFICIAL = "official"


@pytest_asyncio.fixture
async def cache(tmp_path: Path) -> AsyncIterator[TranslationCache]:
    store = TranslationCache(tmp_path / "translations.db")
    yield store
    await store.close()


def _recorder(name: str) -> tuple[FunctionModel, list[tuple[str | None, str]]]:
    """记下每次请求的 (system, user); 没发 system 消息时为 ``None``."""
    seen: list[tuple[str | None, str]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        systems = [p.content for p in request.parts if isinstance(p, SystemPromptPart)]
        users = [str(p.content) for p in request.parts if isinstance(p, UserPromptPart)]
        seen.append((systems[0] if systems else None, users[0]))
        return ModelResponse(parts=[TextPart(GOOD)])

    return FunctionModel(respond, model_name=name), seen


def _kind(system: str | None, user: str) -> str:
    if system is None:
        return BARE
    return OFFICIAL if user != SRC else CONFIGURED


@pytest.mark.asyncio
async def test_rejected_translations_are_asked_again_in_the_other_style(cache: TranslationCache) -> None:
    """同一份原文每次跳过缓存重问都换一种问法; 换了翻译器 (另一个任务、重启之后) 仍接着轮."""
    model, seen = _recorder("sakura-14b-v2")
    for _ in range(4):
        translator = LLMTranslator(model, cache, rate_limit=1000.0)
        assert await translator.translate(SRC, ZH, PLOT, use_cache=False) == GOOD
    assert [_kind(*call) for call in seen] == [OFFICIAL, BARE, OFFICIAL, BARE]
    assert seen[0] == build_retry_prompts(ZH, SRC, [PLACEHOLDER_NOTE], sakura=True)
    assert seen[1][1] == SRC


@pytest.mark.parametrize("field_prompts", [None, {PLOT: "影片简介的自定义说明"}])
@pytest.mark.asyncio
async def test_overviews_never_send_the_bare_text(
    cache: TranslationCache, field_prompts: Mapping[MetadataField, str] | None
) -> None:
    """演员简介只发原文时模型会编造履历: 另一种问法用通用提示词; 影片简介的自定义说明与它无关."""
    model, seen = _recorder("sakura-14b")
    translator = LLMTranslator(model, cache, rate_limit=1000.0, field_prompts=field_prompts)
    for _ in range(3):
        assert await translator.translate_overview(SRC, ZH, use_cache=False) == GOOD
    assert [_kind(*call) for call in seen] == [OFFICIAL, CONFIGURED, OFFICIAL]
    assert seen[1][0] == translator.overview_prompt(ZH, placeholders=True)


@pytest.mark.parametrize(
    ("model_name", "field", "target", "text", "system_prompt", "field_prompts", "expected"),
    [
        ("Sakura-32B", PLOT, ZH, SRC, None, None, OFFICIAL),
        ("sakura-14b", PLOT, ZH, SRC, "  ", {PLOT: ""}, OFFICIAL),  # 空白的自定义等于没设
        ("sakura-14b", PLOT, ZH, SRC, None, {MetadataField.TITLE: "标题说明"}, OFFICIAL),  # 只改了别的字段
        ("sakura-14b", PLOT, ZH, SRC, "自己写的指令", None, CONFIGURED),
        ("sakura-14b", PLOT, ZH, SRC, None, {PLOT: "自己写的说明"}, CONFIGURED),
        ("sakura-14b", MetadataField.TITLE, ZH, SRC, None, None, CONFIGURED),
        ("sakura-14b", PLOT, Language.ZH_TW, SRC, None, None, CONFIGURED),
        ("sakura-14b", PLOT, ZH, "A woman meets her old boss at a hot spring inn.", None, None, CONFIGURED),
        ("qwen3-14b", PLOT, ZH, SRC, None, None, CONFIGURED),
    ],
)
@pytest.mark.asyncio
async def test_only_sakura_plots_with_builtin_prompts_change_style(
    model_name: str,
    field: MetadataField,
    target: Language,
    text: str,
    system_prompt: str | None,
    field_prompts: Mapping[MetadataField, str] | None,
    expected: str,
) -> None:
    model, seen = _recorder(model_name)
    translator = LLMTranslator(model, None, rate_limit=1000.0, system_prompt=system_prompt, field_prompts=field_prompts)
    await translator.translate(text, target, field)
    system, user = seen[0]
    if expected == OFFICIAL:
        assert (system, user) == build_retry_prompts(target, text, [PLACEHOLDER_NOTE], sakura=True)
    else:
        assert (
            user == text
            and system is not None
            and system.startswith(
                build_system_prompt(target, field, system_prompt=system_prompt, field_prompts=field_prompts)
            )
        )


@pytest.mark.asyncio
async def test_other_models_rows_do_not_count_as_asked(cache: TranslationCache) -> None:
    """换了模型从头轮: 别的模型问过什么不算."""
    other, _ = _recorder("sakura-7b")
    await LLMTranslator(other, cache, rate_limit=1000.0).translate(SRC, ZH, PLOT, use_cache=False)
    model, seen = _recorder("sakura-14b")
    await LLMTranslator(model, cache, rate_limit=1000.0).translate(SRC, ZH, PLOT, use_cache=False)
    assert [_kind(*call) for call in seen] == [OFFICIAL]


@pytest.mark.parametrize(
    ("asked_at", "expected"),
    [
        ([None, None], 0),
        (["2026-01-01T00:00:00+00:00", None], 1),
        (["2026-01-02T00:00:00+00:00", "2026-01-01T00:00:00+00:00"], 1),
        (["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"], 0),
        (["", "2026-01-01T00:00:00+00:00"], 0),  # 问过但时间不详: 当最久以前
        (["", None], 1),
    ],
)
def test_next_request_takes_the_least_recently_asked(asked_at: list[str | None], expected: int) -> None:
    requests = sakura_requests("原文", ("系统", "指令：原文"))
    assert next_request(requests, asked_at) is requests[expected]


def test_next_request_rejects_mismatched_lengths() -> None:
    with pytest.raises(ValueError, match="数目不一致"):
        next_request(sakura_requests("原文", ("系统", "指令：原文")), [None])


def test_echo_source_excludes_the_original_text() -> None:
    assert sakura_requests("原文", ("系统", "指令：原文")) == (
        AskRequest("系统", "指令：原文", "系统 指令：", "原文"),
        AskRequest("", "原文", "", "原文"),
    )
