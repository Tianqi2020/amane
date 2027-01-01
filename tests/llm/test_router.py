"""问模型入口 (``llm/router.py``): 按任务取型号、主用换备用、留存与 ``llm_calls`` 的记录."""

import json
import sqlite3
import subprocess
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from amane import task_issues
from amane.aggregate.reconcile import compare_field
from amane.aggregate.unmask_llm import UnmaskQuestion
from amane.config import NfoImportConfig, NfoLlmProvider
from amane.config.manager import LlmTask, TaskModel
from amane.enums import ApiType, MetadataField
from amane.handlers.protocol import TaskResult
from amane.llm import claude_cli
from amane.llm.adjudicator import Choice, build_adjudicator, call_signature
from amane.llm.fallback import collect_fallbacks
from amane.llm.router import ModelRouter, task_settings, usable, uses_cli
from amane.llm.rulings import RulingStore, ruling_scope
from amane.llm.series_kind import KindQuestion, build_series_kind_judge

CONFLICTS = [compare_field(MetadataField.TITLE, "中文标题", "日本語タイトル", {"dmm": "日本語タイトル"})]
ANSWER = json.dumps(
    {"rulings": [{"field": "title", "choice": "nfo", "confidence": 0.9, "reason": "中文是译文"}]}, ensure_ascii=False
)
REFUSED = "API Error: Opus 5.6's safeguards flagged this message"


class _Claude:
    """假的 ``claude`` 子进程: 按 ``--model`` 给答复, 记下每次的参数与输入."""

    def __init__(self, answers: dict[str, subprocess.CompletedProcess[bytes]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str | None, str, bytes]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        model = args[args.index("--model") + 1]
        fallback = args[args.index("--fallback-model") + 1] if "--fallback-model" in args else None
        self.calls.append((model, fallback, args[args.index("--system-prompt") + 1], kwargs["input"]))
        return self.answers[model]


def _ok(text: str, model: str) -> subprocess.CompletedProcess[bytes]:
    body = {"type": "result", "result": text, "modelUsage": {model: {"outputTokens": 10}}}
    return subprocess.CompletedProcess([], 0, json.dumps(body, ensure_ascii=False).encode(), b"")


def _error(message: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], 1, b"", message.encode())


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(**answers: subprocess.CompletedProcess[bytes]) -> _Claude:
        fake = _Claude({name.replace("_", "-"): answer for name, answer in answers.items()})
        monkeypatch.setattr(claude_cli.subprocess, "run", fake)
        monkeypatch.setattr(claude_cli, "_run_tree", fake)
        return fake

    monkeypatch.setattr(claude_cli.shutil, "which", lambda name: f"/fake/{name}")
    return install


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[RulingStore]:
    kept = RulingStore(tmp_path / "llm_rulings.db")
    yield kept
    await kept.close()


def _config(tmp_path: Path, **kwargs: Any) -> NfoImportConfig:
    kwargs.setdefault("provider", NfoLlmProvider.CLAUDE_CLI)
    return NfoImportConfig(llm_enabled=True, cli_workdir=str(tmp_path / "work"), **kwargs)


def _rows(tmp_path: Path, table: str) -> list[dict[str, Any]]:
    connection = sqlite3.connect(tmp_path / "llm_rulings.db")
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]
    finally:
        connection.close()


def test_task_override_falls_back_to_the_shared_settings() -> None:
    config = NfoImportConfig(
        llm_enabled=True,
        task_models={
            LlmTask.GENRE: TaskModel(model="claude-sonnet-latest", fallback_model=""),
            LlmTask.UNMASK: TaskModel(provider=NfoLlmProvider.CLAUDE_CLI),
        },
    )
    genre = task_settings(config, LlmTask.GENRE)
    assert (genre.provider, genre.model, genre.fallback_model) == (NfoLlmProvider.API, "claude-sonnet-latest", "")
    assert task_settings(config, LlmTask.FIELDS).fallback_model == "auto"
    # 没有密钥: 只有单独改走本机 CLI 的那项能用.
    assert usable(config, LlmTask.UNMASK) and not usable(config, LlmTask.FIELDS)
    assert uses_cli(config) and not uses_cli(NfoImportConfig(llm_enabled=True))


@pytest.mark.asyncio(loop_scope="function")
async def test_refusal_asks_backup_with_the_same_prompts_and_keeps_its_answer(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    fake = claude(opus=_error(REFUSED), claude_opus_5_5=_ok(ANSWER, "claude-opus-5-5"))
    config = _config(tmp_path)
    adjudicator = build_adjudicator(config, store=store)
    assert adjudicator is not None

    with collect_fallbacks() as recorder:
        rulings = await adjudicator.adjudicate("ABC-123", CONFLICTS)

    assert rulings[MetadataField.TITLE].choice is Choice.NFO
    assert [(model, fallback) for model, fallback, _, _ in fake.calls] == [
        ("opus", "claude-opus-5-5"),
        ("claude-opus-5-5", None),
    ]
    assert fake.calls[0][2:] == fake.calls[1][2:]  # system 与 user 逐字相同
    assert recorder.summary() == "改用备用型号 1 次（备用答出 1 次）"
    [kept] = _rows(tmp_path, "rulings")
    assert kept["model"] == "claude_cli/claude-opus-5-5"
    assert kept["fallback_from"] == call_signature(config).model
    assert kept["primary_failure"] == "内容审核拦截"
    [call] = _rows(tmp_path, "llm_calls")
    assert (call["task"], call["subject"], call["result"], call["ruling_id"]) == (
        "fields",
        "ABC-123",
        "备用答出",
        kept["id"],
    )

    # 再来一次直接用留存; 强制重判先问主用.
    await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert len(fake.calls) == 2
    with ruling_scope(force=True):
        await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert fake.calls[2][0] == "opus"


@pytest.mark.asyncio(loop_scope="function")
async def test_usage_limit_does_not_ask_backup(claude: Any, store: RulingStore, tmp_path: Path) -> None:
    fake = claude(opus=_error("usage limit reached"))
    adjudicator = build_adjudicator(_config(tmp_path), store=store)
    assert adjudicator is not None
    assert await adjudicator.try_adjudicate("ABC-123", CONFLICTS) is None
    assert len(fake.calls) == 1
    assert adjudicator.cooldown_until is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_both_blocked_keeps_the_blocked_reason(claude: Any, tmp_path: Path) -> None:
    claude(opus=_error(REFUSED), claude_opus_5_5=_error(REFUSED))
    adjudicator = build_adjudicator(_config(tmp_path))
    assert adjudicator is not None
    rulings = await adjudicator.adjudicate("ABC-123", CONFLICTS)
    ruling = rulings[MetadataField.TITLE]
    assert ruling.failed and ruling.reason.endswith("内容审核拦截")


@pytest.mark.asyncio(loop_scope="function")
async def test_claude_code_own_switch_is_recorded_and_not_repeated(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    fake = claude(opus=_ok(ANSWER, "claude-opus-5-5"))
    adjudicator = build_adjudicator(_config(tmp_path), store=store)
    assert adjudicator is not None
    await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert len(fake.calls) == 1
    [call] = _rows(tmp_path, "llm_calls")
    assert call["backup_model"] == "claude-opus-5-5" and "Claude Code" in call["reason"]
    assert _rows(tmp_path, "rulings")[0]["model"] == "claude_cli/claude-opus-5-5"


@pytest.mark.asyncio(loop_scope="function")
async def test_judge_logs_every_call(claude: Any, store: RulingStore, tmp_path: Path) -> None:
    answer = json.dumps({"results": [{"number": "A-1", "kind": "reissue", "confidence": 0.9}]})
    claude(opus=_ok(answer, "claude-opus-5-6"))
    router = ModelRouter(store=store)
    judge = build_series_kind_judge(_config(tmp_path), router=router)
    assert judge is not None
    assert await judge.judge([KindQuestion(number="A-1", title="t", series="s", why="w")])
    [call] = _rows(tmp_path, "llm_calls")
    assert (call["task"], call["primary_model"], call["result"], call["backup_name"]) == (
        "series_kind",
        "claude-opus-5-6",
        "主用答出",
        None,
    )


def _api_config() -> NfoImportConfig:
    return NfoImportConfig(
        llm_enabled=True,
        api_key="k",
        api_type=ApiType.CHAT,
        base_url="https://relay.invalid/v1",
        model="model-a",
        fallback_model="model-b",
        rate_limit=100,
    )


def _scripted(monkeypatch: pytest.MonkeyPatch, **answers: str | Exception) -> list[tuple[str, list[str]]]:
    """接口方式: 按型号名给答复; 返回每次请求的 (型号, 提示词)."""
    calls: list[tuple[str, list[str]]] = []

    def build(api_type: ApiType, *, model: str, **kwargs: Any) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            parts = [p.content for m in messages for p in m.parts if isinstance(p, SystemPromptPart | UserPromptPart)]
            calls.append((model, [str(part) for part in parts]))
            answer = answers[model.replace("-", "_")]
            if isinstance(answer, Exception):
                raise answer
            return ModelResponse(parts=[TextPart(answer)])

        return FunctionModel(respond, model_name=model)

    monkeypatch.setattr("amane.llm.router.build_model", build)
    return calls


def _unmask_answer(*ids: int) -> str:
    return json.dumps({"rulings": [{"id": i, "scores": {"痴漢": 0.9, "痴女": 0.1}, "reason": "r"} for i in ids]})


def _questions(ids: Sequence[int]) -> list[UnmaskQuestion]:
    return [
        UnmaskQuestion(
            id=i, field=MetadataField.TITLE, start=0, masked="痴●", window="痴●電車", options=("痴漢", "痴女")
        )
        for i in ids
    ]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("backup", "answered_by"),
    [
        (_unmask_answer(1, 2), {1: "model-a", 2: "model-b"}),  # 备用答全: 主用已答的题仍用主用的, 只有没答的用备用的
        (_unmask_answer(2), {1: "model-a", 2: "model-b"}),  # 各答一半: 各记各的型号
        (RuntimeError("down"), {1: "model-a"}),
    ],
)
async def test_unmask_incomplete_asks_backup_for_the_whole_batch(
    monkeypatch: pytest.MonkeyPatch, backup: str | Exception, answered_by: dict[int, str]
) -> None:
    calls = _scripted(monkeypatch, model_a=_unmask_answer(1), model_b=backup)
    adjudicator = build_adjudicator(_api_config())
    assert adjudicator is not None
    got = await adjudicator.adjudicate_unmask("ABC-123", "片名", _questions([1, 2]))
    assert got is not None and {i: ruling.model for i, ruling in got.items()} == answered_by
    assert [model for model, _ in calls] == ["model-a", "model-b"]
    assert calls[0][1] == calls[1][1]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("minutes", "asked"), [(30, ["model-a", "model-b", "model-b"]), (0, ["model-a", "model-b"] * 2)]
)
async def test_missing_model_is_skipped_for_the_configured_minutes(
    monkeypatch: pytest.MonkeyPatch, minutes: int, asked: list[str]
) -> None:
    missing = ModelHTTPError(404, "model-a", "not found")
    calls = _scripted(monkeypatch, model_a=missing, model_b=ANSWER)
    adjudicator = build_adjudicator(_api_config().model_copy(update={"fallback_skip_minutes": minutes}))
    assert adjudicator is not None
    for _ in range(2):
        await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert [model for model, _ in calls] == asked


@pytest.mark.asyncio(loop_scope="function")
async def test_task_result_counts_backup_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    _scripted(monkeypatch, model_a="抱歉，我无法处理这个内容。", model_b=ANSWER)
    adjudicator = build_adjudicator(_api_config())
    assert adjudicator is not None

    class _Handler:
        async def handle(self, payload: dict) -> TaskResult[dict]:
            await adjudicator.adjudicate("ABC-123", CONFLICTS)
            return TaskResult(success=True, result={})

    result = await task_issues.run_collecting(_Handler(), {})  # type: ignore[arg-type]
    assert result.as_dict() == {"llm_fallbacks": "改用备用型号 1 次（备用答出 1 次）"}


@pytest.mark.asyncio(loop_scope="function")
async def test_old_rulings_table_gets_the_new_columns(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "llm_rulings.db")
    connection.execute(
        "CREATE TABLE rulings (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, model TEXT NOT NULL,"
        " model_resolved TEXT, params TEXT NOT NULL, system_hash TEXT NOT NULL, user_hash TEXT NOT NULL,"
        " prompt_version TEXT NOT NULL, code_version TEXT NOT NULL, kind TEXT NOT NULL, fields TEXT NOT NULL,"
        " number TEXT NOT NULL, media_file_id INTEGER, metadata_id INTEGER, task_id INTEGER, response TEXT NOT NULL,"
        " created_at TEXT NOT NULL, superseded_by INTEGER)"
    )
    connection.commit()
    connection.close()
    store = RulingStore(tmp_path / "llm_rulings.db")
    try:
        assert await store.seen_models() == []
    finally:
        await store.close()
    connection = sqlite3.connect(tmp_path / "llm_rulings.db")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(rulings)")}
    connection.close()
    assert {"fallback_from", "primary_failure"} <= columns


# ── (fork, Q539 / Q540) 打码还原的备用型号与失败类别 ──────────────────────────

_PRIMARY, _BACKUP = "claude-opus-5-5", "claude-sonnet-5-5"


def _unmask_adjudicator(tmp_path: Path, store: RulingStore | None = None, fallback: str = _BACKUP) -> Any:
    adjudicator = build_adjudicator(_config(tmp_path, model=_PRIMARY), store=store, unmask_fallback=fallback)
    assert adjudicator is not None
    return adjudicator


@pytest.mark.asyncio(loop_scope="function")
async def test_unmask_refusal_asks_the_unmask_backup_once_and_records_it(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    fake = claude(
        claude_opus_5_5=_ok("I can't help with this one.", _PRIMARY),
        claude_sonnet_5_5=_ok(_unmask_answer(1, 2), _BACKUP),
    )

    got = await _unmask_adjudicator(tmp_path, store).adjudicate_unmask("ABC-123", "片名", _questions([1, 2]))

    assert got is not None and {i: r.model for i, r in got.items()} == {1: _BACKUP, 2: _BACKUP}
    assert [model for model, *_ in fake.calls] == [_PRIMARY, _BACKUP]
    assert fake.calls[0][2:] == fake.calls[1][2:]  # 不带上一次的回答
    [kept] = _rows(tmp_path, "rulings")
    assert kept["model_resolved"] == _BACKUP


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "answer", [_ok(_unmask_answer(1, 2), _PRIMARY), _error("usage limit reached")], ids=["答全", "额度到顶"]
)
async def test_unmask_backup_is_not_asked(claude: Any, tmp_path: Path, answer: Any) -> None:
    fake = claude(claude_opus_5_5=answer)
    await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _questions([1, 2]))
    assert [model for model, *_ in fake.calls] == [_PRIMARY]


@pytest.mark.asyncio(loop_scope="function")
async def test_blank_unmask_fallback_means_no_backup(claude: Any, tmp_path: Path) -> None:
    fake = claude(claude_opus_5_5=_ok("I can't help with this one.", _PRIMARY))
    adjudicator = _unmask_adjudicator(tmp_path, fallback="")
    assert await adjudicator.adjudicate_unmask("ABC-123", "片名", _questions([1])) is None
    assert [model for model, *_ in fake.calls] == [_PRIMARY]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("text", "cause", "missing"),
    [
        ("I can't help with this one.", "拒答", [1, 2]),
        ("好的, 第一题选痴漢", "答复无法解析", [1, 2]),
        (_unmask_answer(1), "少答 1 题", [2]),
    ],
)
async def test_unmask_failures_are_logged_by_category_without_the_answer(
    claude: Any, tmp_path: Path, text: str, cause: str, missing: list[int]
) -> None:
    claude(claude_opus_5_5=_ok(text, _PRIMARY), claude_sonnet_5_5=_ok(text, _BACKUP))

    with capture_logs() as logs:
        await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _questions([1, 2]))

    failed = [entry for entry in logs if entry["event"] == "打码还原裁决答复没通过检查"]
    assert [(e["role"], e["model"], e["cause"], e["questions"]) for e in failed] == [
        ("主用", _PRIMARY, cause, missing),
        ("备用", _BACKUP, cause, missing),
    ]
    assert all(text not in str(entry) and "痴●" not in str(entry) for entry in failed)


# ── (fork, 用户 12-31) 打码还原: 主用没作答时交备用, 词表 minor 类的题留给用户 ─────


def _minor(ids: Sequence[int]) -> list[UnmaskQuestion]:
    return [replace(question, minor=True) for question in _questions(ids)]


def _declined_item(question_id: int) -> str:
    item = {"id": question_id, "scores": {"痴漢": 0, "痴女": 0}, "reason": "我不能协助"}
    return json.dumps({"rulings": [item]}, ensure_ascii=False)


@pytest.mark.asyncio(loop_scope="function")
async def test_declined_ordinary_item_goes_to_the_backup(claude: Any, tmp_path: Path) -> None:
    fake = claude(
        claude_opus_5_5=_ok(_declined_item(1), _PRIMARY),
        claude_sonnet_5_5=_ok(_unmask_answer(1), _BACKUP),
    )
    got = await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _questions([1]))
    assert got is not None and got[1].model == _BACKUP and not got[1].unanswered
    assert [model for model, *_ in fake.calls] == [_PRIMARY, _BACKUP]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "answer",
    [_ok(_declined_item(1), _PRIMARY), _ok("这类内容我不能协助。", _PRIMARY), _error(REFUSED)],
    ids=["逐题没作答", "整段没作答", "内容审核拦截"],
)
async def test_declined_minor_item_is_left_to_the_user(
    claude: Any, store: RulingStore, tmp_path: Path, answer: Any
) -> None:
    fake = claude(claude_opus_5_5=answer, claude_sonnet_5_5=_ok(_unmask_answer(1), _BACKUP))
    got = await _unmask_adjudicator(tmp_path, store).adjudicate_unmask("ABC-123", "片名", _minor([1]))
    assert got is not None and got[1].unanswered and got[1].scores == {}
    # 不问备用, 也不让 Claude Code 自己换型号
    assert [(model, fallback) for model, fallback, *_ in fake.calls] == [(_PRIMARY, None)]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "answer",
    [_ok("好的, 第一题选痴漢", _PRIMARY), _error("request timed out")],
    ids=["格式错", "出错"],
)
async def test_unfinished_minor_item_still_goes_to_the_backup(claude: Any, tmp_path: Path, answer: Any) -> None:
    fake = claude(claude_opus_5_5=answer, claude_sonnet_5_5=_ok(_unmask_answer(1), _BACKUP))
    got = await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _minor([1]))
    assert got is not None and got[1].model == _BACKUP and not got[1].unanswered
    assert [model for model, *_ in fake.calls][-1] == _BACKUP


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "answer",
    [
        _ok('{"rulings": []}', _PRIMARY),
        _ok(_unmask_answer(2), _PRIMARY),
        _ok(
            json.dumps({"rulings": [{"id": 1, "scores": {"痴漢": 0.9}, "reason": "是痴漢"}]}, ensure_ascii=False),
            _PRIMARY,
        ),
    ],
    ids=["空答复", "没有这一题", "没给全部分数"],
)
async def test_minor_item_missing_from_a_valid_reply_is_left_to_the_user(
    claude: Any, tmp_path: Path, answer: Any
) -> None:
    """答复是合规 JSON 却没有这一题: 悄悄没作答, 和拒答一样留给用户, 不交备用型号."""
    fake = claude(claude_opus_5_5=answer, claude_sonnet_5_5=_ok(_unmask_answer(1), _BACKUP))
    got = await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _minor([1]))
    assert got is not None and got[1].unanswered and got[1].scores == {}
    assert [model for model, *_ in fake.calls] == [_PRIMARY]


@pytest.mark.asyncio(loop_scope="function")
async def test_items_the_primary_answered_keep_its_answer_when_the_backup_fills_the_rest(
    claude: Any, tmp_path: Path
) -> None:
    """备用型号答全时, 主用已答的题仍用主用的答案, 只有主用没答的题用备用的."""
    fake = claude(
        claude_opus_5_5=_ok(_unmask_answer(1), _PRIMARY), claude_sonnet_5_5=_ok(_unmask_answer(1, 2), _BACKUP)
    )
    got = await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", _questions([1, 2]))
    assert got is not None and {i: r.model for i, r in got.items()} == {1: _PRIMARY, 2: _BACKUP}
    assert [model for model, *_ in fake.calls] == [_PRIMARY, _BACKUP]


@pytest.mark.asyncio(loop_scope="function")
async def test_minor_items_are_asked_apart_from_the_rest(claude: Any, tmp_path: Path) -> None:
    fake = claude(claude_opus_5_5=_ok(_declined_item(2), _PRIMARY), claude_sonnet_5_5=_ok(_unmask_answer(1), _BACKUP))
    got = await _unmask_adjudicator(tmp_path).adjudicate_unmask("ABC-123", "片名", [*_questions([1]), *_minor([2])])
    assert got is not None and got[1].model == _BACKUP and got[2].unanswered
    assert [model for model, *_ in fake.calls] == [_PRIMARY, _BACKUP, _PRIMARY]
