"""系列清单作品种类的大模型判定 (``llm/series_kind.py``): 提示、解析、按字数分批、请求方式切换."""

import json
from typing import cast

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.config import NfoImportConfig, NfoLlmProvider
from amane.db.models import SeriesWorkKind
from amane.llm import offline
from amane.llm.claude_cli import ClaudeCliClient, CliAnswer
from amane.llm.failures import TranslationFailureKind, collect_failures
from amane.llm.fallback import CLI_UNREACHABLE
from amane.llm.series_kind import (
    ClaudeCliSeriesKindJudge,
    KindQuestion,
    LLMSeriesKindJudge,
    batch_questions,
    build_series_kind_judge,
    build_user_prompt,
    parse_rulings,
    question_line,
)


def _q(number: str, title: str = "標題", **kw: object) -> KindQuestion:
    return KindQuestion(number=number, title=title, series="系列甲", why="标题与更早的作品相同", **kw)  # type: ignore[arg-type]


def _answer(*items: dict[str, object]) -> str:
    return json.dumps({"results": list(items)}, ensure_ascii=False)


def test_prompt_lists_work_facts_and_suspected_original() -> None:
    q = _q(
        "A-2",
        "拆开的一部",
        release="2026-11-20",
        runtime_mins=40,
        labels=("ベスト・総集編分类",),
        origin="A-1",
        origin_title="原片",
        origin_release="2017-03-19",
        origin_runtime_mins=120,
        actors=("甲", "乙"),
        origin_actors=("甲",),
    )
    line = question_line(q)
    assert line.startswith("A-2 | 拆开的一部 | 2026-11-20 | 40 分 | ベスト・総集編分类 | ")
    assert " | 甲、乙 | " in line  # 每部作品的演员名单
    assert line.endswith("疑似原片: A-1 / 原片 / 2017-03-19 / 120 分 / 甲")
    prompt = build_user_prompt([q, _q("B-1")])
    assert prompt.splitlines()[0] == "系列: 系列甲" and prompt.count("系列: ") == 1  # 同系列连着的只写一次系列名


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            _answer({"number": "A-1", "kind": "split", "confidence": 0.9, "original": "A-0", "reason": "r"}),
            [("A-1", SeriesWorkKind.SPLIT, 0.9, "A-0")],
            id="ok",
        ),
        pytest.param(
            "<think>想一想</think>" + _answer({"number": "A-1", "kind": "original", "confidence": 0.7}),
            [("A-1", SeriesWorkKind.ORIGINAL, 0.7, None)],
            id="think-block-stripped",
        ),
        pytest.param(
            _answer({"number": "A-1", "kind": "split", "confidence": 0.9, "original": "X-9"}),
            [("A-1", SeriesWorkKind.SPLIT, 0.9, None)],
            id="original-must-be-the-suspected-one",
        ),
        pytest.param(
            _answer(
                {"number": "NOPE", "kind": "split", "confidence": 1},
                {"number": "A-1", "kind": "movie", "confidence": 1},
                {"number": "A-1", "kind": "edition", "confidence": 2},
                {"number": "A-1", "kind": "edition", "confidence": 0.8},
                {"number": "A-1", "kind": "compilation", "confidence": 0.8},
            ),
            [("A-1", SeriesWorkKind.EDITION, 0.8, None)],
            id="bad-items-dropped-duplicates-ignored",
        ),
        pytest.param(
            _answer({"number": "A-1", "kind": "undecided", "confidence": 0.2, "reason": "证据不足"}),
            [("A-1", None, 0.2, None)],
            id="explicit-undecided",
        ),
        pytest.param(
            _answer({"number": "A-1", "confidence": 0.9, "reason": "漏写 kind"}), [], id="missing-kind-dropped"
        ),
        pytest.param(_answer(), [], id="empty-results"),
        pytest.param("不是 JSON", None, id="no-json"),
        pytest.param('{"results": 3}', None, id="results-not-a-list"),
        pytest.param("{broken", None, id="invalid-json"),
        pytest.param(None, None, id="no-answer"),
    ],
)
def test_parse_rulings(
    text: str | None, expected: list[tuple[str, SeriesWorkKind | None, float, str | None]] | None
) -> None:
    got = parse_rulings(text, [_q("A-1", origin="A-0")])
    assert (got if got is None else [(r.number, r.kind, r.confidence, r.original) for r in got]) == expected


def test_batches_split_by_items_and_by_chars() -> None:
    qs = [_q(f"A-{i}", "あ" * 100) for i in range(7)]
    assert [len(b) for b in batch_questions(qs, max_items=3)] == [3, 3, 1]
    line = len(question_line(qs[0]))
    by_chars = batch_questions(qs, max_items=100, max_chars=line * 2 + 5)
    assert [len(b) for b in by_chars] == [2, 2, 2, 1]
    assert [q.number for b in by_chars for q in b] == [q.number for q in qs]  # 顺序不乱, 不丢


def test_batch_edge_cases() -> None:
    assert batch_questions([]) == []
    huge = _q("A-1", "あ" * 5000)  # 标题只截前 120 字送出, 单部不会撑爆一批
    assert [len(b) for b in batch_questions([huge, _q("A-2")], max_chars=10)] == [1, 1]
    # 一批里番号不重复: 不同清单里同号的作品分到不同批, 答复才能按番号对回作品.
    assert [[q.number for q in b] for b in batch_questions([_q("A-1"), _q("A-1"), _q("A-2")])] == [
        ["A-1"],
        ["A-1", "A-2"],
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_api_judge_sends_prompt_and_parses() -> None:
    seen: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(str(messages[0].parts[-1].content))  # type: ignore[union-attr]
        return ModelResponse(parts=[TextPart(_answer({"number": "A-1", "kind": "compilation", "confidence": 0.95}))])

    judge = LLMSeriesKindJudge(FunctionModel(respond), rate_limit=100)
    rulings = await judge.judge([_q("A-1")])
    assert rulings is not None and rulings[0].kind is SeriesWorkKind.COMPILATION
    assert "A-1 | 標題" in seen[0]


@pytest.mark.asyncio(loop_scope="function")
async def test_api_judge_failure_returns_none() -> None:
    def boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("down")

    assert await LLMSeriesKindJudge(FunctionModel(boom), rate_limit=100).judge([_q("A-1")]) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_judge_is_gated_when_offline() -> None:
    """离线重算的模型闸门: 不允许调用时不发请求 (合同测试要求每个模型调用点先 check)."""
    calls: list[int] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        return ModelResponse(parts=[TextPart(_answer())])

    with offline.offline_gate(offline.OfflineGate(allow_calls=False)) as gate, pytest.raises(offline.ModelCallSkipped):
        await LLMSeriesKindJudge(FunctionModel(respond), rate_limit=100).judge([_q("A-1")])
    assert calls == [] and gate.needs_model == ["series_kind"]


class _Client:
    def __init__(self, text: str | None) -> None:
        self.text = text
        self.asked: list[tuple[str, str, str]] = []

    async def ask_answer(self, label: str, system: str, user: str) -> CliAnswer:
        self.asked.append((label, system, user))
        return CliAnswer(self.text, failure="" if self.text is not None else "超时")


@pytest.mark.asyncio(loop_scope="function")
async def test_cli_judge() -> None:
    client = _Client(_answer({"number": "A-1", "kind": "reissue", "confidence": 0.85}))
    rulings = await ClaudeCliSeriesKindJudge(client).judge([_q("A-1")])  # type: ignore[arg-type]
    assert rulings is not None and rulings[0].kind is SeriesWorkKind.REISSUE
    assert client.asked[0][0] == "series_kind" and "split 分割版" in client.asked[0][1]
    assert await ClaudeCliSeriesKindJudge(_Client(None)).judge([_q("A-1")]) is None  # type: ignore[arg-type]


def test_build_judge_follows_nfo_import_switches() -> None:
    assert build_series_kind_judge(NfoImportConfig()) is None  # 总开关没开
    assert build_series_kind_judge(NfoImportConfig(llm_enabled=True)) is None  # api 方式缺密钥
    assert isinstance(build_series_kind_judge(NfoImportConfig(llm_enabled=True, api_key="k")), LLMSeriesKindJudge)
    cli = NfoImportConfig(llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI)
    assert isinstance(build_series_kind_judge(cli), ClaudeCliSeriesKindJudge)


def test_undecided_kind_is_parsed_as_none() -> None:
    q = _q("A-1")
    out = parse_rulings(_answer({"number": "A-1", "kind": "undecided", "confidence": 0.3, "reason": "缺演员"}), [q])
    assert out is not None and [(r.number, r.kind, r.reason) for r in out] == [("A-1", None, "缺演员")]


@pytest.mark.asyncio
async def test_failed_request_is_recorded() -> None:
    def refuse(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ConnectionError("refused")

    with collect_failures() as recorder:
        assert await LLMSeriesKindJudge(FunctionModel(refuse)).judge([_q("AAA-001")]) is None
    assert [event.kind for event in recorder.failures] == [TranslationFailureKind.UNREACHABLE]


@pytest.mark.asyncio
async def test_failed_cli_request_is_recorded() -> None:
    class _Down(_Client):
        async def ask_answer(self, label: str, system: str, user: str, **kwargs: str) -> CliAnswer:
            return CliAnswer(None, failure=CLI_UNREACHABLE)

    with collect_failures() as recorder:
        assert await ClaudeCliSeriesKindJudge(cast("ClaudeCliClient", _Down(None))).judge([_q("AAA-001")]) is None
    assert [event.kind for event in recorder.failures] == [TranslationFailureKind.UNREACHABLE]
