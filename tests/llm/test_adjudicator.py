"""冲突裁决: 请求组装与答复解析. 模型经 pydantic-ai ``FunctionModel`` 驱动, 不触网."""

import json

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.reconcile import FieldComparison, compare_field
from amane.enums import MetadataField
from amane.llm.adjudicator import (
    SYSTEM_PROMPT,
    Choice,
    IdentityQuestion,
    LLMAdjudicator,
    SameFilm,
    build_user_prompt,
    parse_identity,
    parse_rulings,
)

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


# --- 身份问题 ---

QUESTION = IdentityQuestion(
    file_duration_minutes=100.4,
    comparisons=[
        compare_field(F.TITLE, "中文标题", "日本語タイトル"),
        compare_field(F.ACTORS, ["甲"], ["乙"]),
        compare_field(F.RELEASE, "2020-01-01", "2021-01-01"),
        compare_field(F.RUNTIME, 100, 130),
        compare_field(F.STUDIO, "甲社", "乙社"),
    ],
)


def _identity(same_film: str, confidence: float = 0.9, reason: str = "理由") -> dict[str, object]:
    return {"same_film": same_film, "confidence": confidence, "reason": reason}


def _with_identity(identity: object, *rulings: dict[str, object]) -> str:
    return json.dumps({"rulings": list(rulings), "identity": identity}, ensure_ascii=False)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_with_identity(_identity("yes", 0.95)), (SameFilm.YES, 0.95)),
        (_with_identity(_identity("no", 0.8)), (SameFilm.NO, 0.8)),
        (_with_identity(_identity("undecided", 0.1)), (SameFilm.UNDECIDED, 0.1)),
        # 带思维链与说明文字仍能取出.
        ("<think>x</think>结论:\n" + _with_identity(_identity("yes", 0.7)), (SameFilm.YES, 0.7)),
        # 缺答 / 坏 JSON / 非法取值 / 越界置信度 / 请求失败: 无法判断.
        (_answer(), (SameFilm.UNDECIDED, 0)),
        (_with_identity(None), (SameFilm.UNDECIDED, 0)),
        (_with_identity("yes"), (SameFilm.UNDECIDED, 0)),
        ("不是 JSON", (SameFilm.UNDECIDED, 0)),
        ('{"identity": ', (SameFilm.UNDECIDED, 0)),
        ("[1, 2]", (SameFilm.UNDECIDED, 0)),
        (_with_identity(_identity("maybe")), (SameFilm.UNDECIDED, 0)),
        (_with_identity(_identity("yes", 1.5)), (SameFilm.UNDECIDED, 0)),
        (None, (SameFilm.UNDECIDED, 0)),
    ],
)
def test_parse_identity(text: str | None, expected: tuple[SameFilm, float]) -> None:
    ruling = parse_identity(text)
    assert (ruling.same_film, ruling.confidence) == expected


def _capture(answer: str) -> tuple[FunctionModel, list[tuple[str, str]]]:
    requests: list[tuple[str, str]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[0]
        assert isinstance(request, ModelRequest)
        system = "".join(str(p.content) for p in request.parts if isinstance(p, SystemPromptPart))
        user = "".join(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        requests.append((system, user))
        return ModelResponse(parts=[TextPart(answer)])

    return FunctionModel(respond), requests


@pytest.mark.asyncio
async def test_adjudicate_identity_is_one_request_with_both_answers() -> None:
    answer = _with_identity(
        _identity("no", 0.9, "演员完全不同"), {"field": "title", "choice": "nfo", "confidence": 0.9}
    )
    model, requests = _capture(answer)

    result = await LLMAdjudicator(model, rate_limit=100).adjudicate_identity("ABC-123", CONFLICTS, QUESTION)

    assert len(requests) == 1
    system, user = requests[0]
    assert system.startswith(SYSTEM_PROMPT) and "identity" in system
    # 字段冲突的请求照旧, 身份问题附在后面: 番号、文件实际时长、两边的身份字段.
    assert user.startswith(build_user_prompt("ABC-123", CONFLICTS))
    assert "视频文件实际时长: 100 分钟" in user
    assert 'nfo = ["甲"]; online = ["乙"]' in user
    assert "nfo = 甲社; online = 乙社" in user
    assert result.identity.same_film is SameFilm.NO
    assert result.identity.reason == "演员完全不同"
    assert result.rulings[F.TITLE].choice is Choice.NFO
    assert result.rulings[F.TAGS].choice is Choice.UNDECIDED


@pytest.mark.asyncio
async def test_adjudicate_identity_without_field_conflicts() -> None:
    model, requests = _capture(_with_identity(_identity("yes", 0.9)))

    result = await LLMAdjudicator(model, rate_limit=100).adjudicate_identity("ABC-123", [], QUESTION)

    assert len(requests) == 1
    assert result.rulings == {}
    assert result.identity.same_film is SameFilm.YES
    assert "番号: ABC-123" in requests[0][1]


@pytest.mark.asyncio
async def test_adjudicate_identity_failure_is_undecided() -> None:
    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("upstream down")

    result = await LLMAdjudicator(FunctionModel(boom), rate_limit=100).adjudicate_identity(
        "ABC-123", CONFLICTS, QUESTION
    )
    assert result.identity.same_film is SameFilm.UNDECIDED
    assert {r.choice for r in result.rulings.values()} == {Choice.UNDECIDED}


@pytest.mark.asyncio
async def test_adjudicate_without_identity_request_is_unchanged() -> None:
    """差别不大时走原来的 adjudicate: 系统提示与用户提示逐字不变, 不提身份."""
    model, requests = _capture(_answer({"field": "title", "choice": "nfo", "confidence": 0.9}))

    await LLMAdjudicator(model, rate_limit=100).adjudicate("ABC-123", CONFLICTS)

    [(system, user)] = requests
    assert system == SYSTEM_PROMPT
    assert user == build_user_prompt("ABC-123", CONFLICTS)
    assert "身份" not in system + user and "identity" not in system
    assert user.startswith("番号: ABC-123\n\n字段 title (标题, 单值)\n  nfo: 中文标题\n  online: 日本語タイトル\n")


@pytest.mark.asyncio
async def test_try_variants_report_request_failure_as_none() -> None:
    """手动重试要区分「请求失败」与「没把握」; 刮削路径用的 adjudicate 仍把失败当作无法判断."""

    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("upstream down")

    adjudicator = LLMAdjudicator(FunctionModel(boom), rate_limit=100)
    assert await adjudicator.try_adjudicate("ABC-123", CONFLICTS) is None
    assert await adjudicator.try_adjudicate_identity("ABC-123", CONFLICTS, QUESTION) is None
    assert {r.choice for r in (await adjudicator.adjudicate("ABC-123", CONFLICTS)).values()} == {Choice.UNDECIDED}
    # 答复正文有但不是约定的 JSON: 同样算失败 (不覆盖原把握度与理由); 刮削路径仍当作没把握.
    garbled = LLMAdjudicator(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("not json")])), rate_limit=100)
    assert await garbled.try_adjudicate("ABC-123", CONFLICTS) is None
    assert await garbled.try_adjudicate_identity("ABC-123", CONFLICTS, QUESTION) is None
    assert {r.choice for r in (await garbled.adjudicate("ABC-123", CONFLICTS)).values()} == {Choice.UNDECIDED}


@pytest.mark.asyncio
async def test_scrape_identity_path_keeps_the_half_that_parsed() -> None:
    """刮削路径 (宽松): 一边漏答或无效不拖累另一边; 手动重试 (严格) 则整体算失败."""
    field = CONFLICTS[0].field
    identity_ok = '"identity": {"same_film": "yes", "confidence": 0.9, "reason": "ok"}'
    rulings_ok = f'"rulings": [{{"field": "{field}", "choice": "online", "confidence": 0.9, "reason": "ok"}}]'

    def adjudicator(body: str) -> LLMAdjudicator:
        return LLMAdjudicator(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(body)])), rate_limit=100)

    only_rulings = adjudicator("{" + rulings_ok + "}")
    got = await only_rulings.adjudicate_identity("ABC-123", CONFLICTS, QUESTION)
    assert got.rulings[field].choice is Choice.ONLINE and got.identity.confidence == 0
    assert await only_rulings.try_adjudicate_identity("ABC-123", CONFLICTS, QUESTION) is None

    bad_rulings = adjudicator('{"rulings": "oops", ' + identity_ok + "}")
    got = await bad_rulings.adjudicate_identity("ABC-123", CONFLICTS, QUESTION)
    assert got.rulings[field].choice is Choice.UNDECIDED and got.identity.confidence == 0.9
    assert await bad_rulings.try_adjudicate_identity("ABC-123", CONFLICTS, QUESTION) is None


@pytest.mark.asyncio
async def test_adjudicate_unmask_one_request_and_failure() -> None:
    from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, unmask_text
    from amane.aggregate.unmask_llm import build_questions

    restored, spans = unmask_text("女子●生", {}, UnmaskOptions())
    questions = build_questions(
        [FieldUnmask(field=MetadataField.TITLE, original="女子●生", restored=restored, spans=spans)]
    )
    model, requests = _capture('{"rulings": [{"id": 1, "choice": "校", "confidence": 0.9, "reason": "r"}]}')
    got = await LLMAdjudicator(model, rate_limit=100).adjudicate_unmask("ABC-123", "片名", questions)
    assert got is not None and got[1].choice == "校"
    [(system, user)] = requests
    assert "还原" in system and "ABC-123" in user and "女子●生" in user

    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("down")

    assert await LLMAdjudicator(FunctionModel(boom), rate_limit=100).adjudicate_unmask("A", "t", questions) is None
    assert await LLMAdjudicator(FunctionModel(boom), rate_limit=100).adjudicate_unmask("A", "t", []) == {}


@pytest.mark.asyncio
async def test_suggest_reviews_one_request_and_failure() -> None:
    from amane.aggregate.review_suggest import SuggestAsker, SuggestQuestion
    from amane.db.models import ReviewSuggestionKind

    questions = [SuggestQuestion(1, "ABC-123 · 甲", ("来源 javdb 写的是「甲」",))]
    model, requests = _capture('{"rulings": [{"id": 1, "choice": "adopt", "confidence": 0.9, "reason": "r"}]}')
    adjudicator = LLMAdjudicator(model, rate_limit=100)
    assert isinstance(adjudicator, SuggestAsker)
    got = await adjudicator.suggest_reviews(ReviewSuggestionKind.COSTAR, questions)
    assert got is not None and got[1].choice == "adopt" and got[1].confidence == 0.9
    [(system, user)] = requests
    assert "共演" in system and "ABC-123 · 甲" in user

    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("down")

    failing = LLMAdjudicator(FunctionModel(boom), rate_limit=100)
    assert await failing.suggest_reviews(ReviewSuggestionKind.COSTAR, questions) is None
    assert await failing.suggest_reviews(ReviewSuggestionKind.COSTAR, []) == {}


def test_identity_block_lists_editions_and_same_number_candidates() -> None:
    from amane.llm.adjudicator import IdentityQuestion, build_identity_block, edition_lines, same_number_lines

    snaps = {
        "dmm": {
            "edition": {"kind": "special", "product_id": "sdde733v", "dvd_id": "SDDE-733-V", "runtime": 160},
            "edition_candidates": [{"kind": "regular", "product_id": "sdde733", "runtime": 120}],
        },
        "javdb": {"title": "x"},
    }
    editions = edition_lines(snaps)
    assert editions == ["dmm: special sdde733v (SDDE-733-V) 片长 160 分", "dmm: regular sdde733 片长 120 分"]
    rows = same_number_lines(
        [{"field": "title", "nfo": "文件时长 120.0 分", "online": "cid1 / 片商甲 / 2010", "site": "dmm"}]
    )
    assert rows == ["dmm: cid1 / 片商甲 / 2010"]
    block = build_identity_block("SDDE-733", IdentityQuestion(120.0, [], editions=editions, same_number=rows))
    assert "DMM 各版本" in block and "sdde733v" in block and "同一番号下的其它候选" in block
