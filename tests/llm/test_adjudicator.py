"""冲突裁决: 请求组装与答复解析. 模型经 pydantic-ai ``FunctionModel`` 驱动, 不触网."""

import json

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.reconcile import FieldComparison, compare_field
from amane.enums import MetadataField
from amane.llm.adjudicator import Choice, LLMAdjudicator, parse_rulings

F = MetadataField

CONFLICTS: list[FieldComparison] = [
    compare_field(F.TITLE, "中文标题", "日本語タイトル", {"dmm": "日本語タイトル", "javdb": "日本語タイトル"}),
    compare_field(F.TAGS, ["巨乳"], ["巨乳", "单体作品"]),
]


def _answer(*rulings: dict[str, object]) -> str:
    return json.dumps({"rulings": list(rulings)}, ensure_ascii=False)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            _answer(
                {"field": "title", "choice": "nfo", "confidence": 0.9, "reason": "中文是日文标题的译文"},
                {"field": "tags", "choice": "union", "confidence": 0.7},
            ),
            {F.TITLE: (Choice.NFO, 0.9), F.TAGS: (Choice.UNION, 0.7)},
        ),
        # 带思维链与说明文字的正文仍能取出 JSON.
        (
            "<think>x {not json}</think>结论如下:\n"
            + _answer({"field": "title", "choice": "online", "confidence": 0.8}),
            {F.TITLE: (Choice.ONLINE, 0.8), F.TAGS: (Choice.UNDECIDED, 0)},
        ),
        # 单值字段不允许合并; 未请求的字段被忽略.
        (
            _answer(
                {"field": "title", "choice": "union", "confidence": 1},
                {"field": "studio", "choice": "nfo", "confidence": 1},
            ),
            {F.TITLE: (Choice.UNDECIDED, 0), F.TAGS: (Choice.UNDECIDED, 0)},
        ),
        # 非法输出一律无法判断.
        (None, {F.TITLE: (Choice.UNDECIDED, 0), F.TAGS: (Choice.UNDECIDED, 0)}),
        ("我觉得应该用 nfo", {F.TITLE: (Choice.UNDECIDED, 0), F.TAGS: (Choice.UNDECIDED, 0)}),
        (
            _answer({"field": "title", "choice": "maybe", "confidence": 0.9}),
            {F.TITLE: (Choice.UNDECIDED, 0), F.TAGS: (Choice.UNDECIDED, 0)},
        ),
        (
            _answer({"field": "title", "choice": "nfo", "confidence": 1.5}),
            {F.TITLE: (Choice.UNDECIDED, 0), F.TAGS: (Choice.UNDECIDED, 0)},
        ),
    ],
)
def test_parse_rulings(text: str | None, expected: dict[MetadataField, tuple[Choice, float]]) -> None:
    rulings = parse_rulings(text, CONFLICTS)
    assert {field: (r.choice, r.confidence) for field, r in rulings.items()} == expected


@pytest.mark.asyncio
async def test_adjudicate_sends_candidates_and_evidence() -> None:
    prompts: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[0]
        assert isinstance(request, ModelRequest)
        prompts.extend(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        return ModelResponse(parts=[TextPart(_answer({"field": "title", "choice": "nfo", "confidence": 0.95}))])

    rulings = await LLMAdjudicator(FunctionModel(respond), rate_limit=100).adjudicate("ABC-123", CONFLICTS)

    assert rulings[F.TITLE].choice is Choice.NFO
    assert rulings[F.TAGS].choice is Choice.UNDECIDED
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "ABC-123" in prompt
    assert "evidence dmm: 日本語タイトル" in prompt
    assert '["巨乳", "单体作品"]' in prompt


@pytest.mark.asyncio
async def test_adjudicate_failure_and_empty() -> None:
    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("upstream down")

    adjudicator = LLMAdjudicator(FunctionModel(boom), rate_limit=100)
    rulings = await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert {r.choice for r in rulings.values()} == {Choice.UNDECIDED}
    # 没有冲突不发请求.
    assert await adjudicator.adjudicate("ABC-123", []) == {}
