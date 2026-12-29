"""大模型裁决答复的留存与复用 (``llm/rulings.py`` 与 ``_BaseAdjudicator._ask_kept``). 模型经 ``FunctionModel`` 驱动, 不触网."""

import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.reconcile import FieldComparison, compare_field
from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, unmask_text
from amane.aggregate.unmask_llm import SINGLE_CHOICE_PROMPT, build_questions, build_user_prompt
from amane.config import NfoImportConfig, NfoLlmProvider
from amane.enums import MetadataField
from amane.handlers.models import ScrapePayload
from amane.llm.adjudicator import (
    PROMPT_VERSION,
    Choice,
    LLMAdjudicator,
    call_signature,
)
from amane.llm.claude_cli import answer_model
from amane.llm.rulings import CallSignature, RulingStore, attach_scope_metadata, redact_url, ruling_scope

F = MetadataField

CONFLICTS: list[FieldComparison] = [
    compare_field(F.TITLE, "中文标题", "日本語タイトル"),
    compare_field(F.TAGS, ["巨乳"], ["巨乳", "单体作品"]),
]
SIG = CallSignature(model="claude_cli/opus")


def _answer(title: str = "nfo", tags: str = "union", identity: object = None) -> str:
    body: dict[str, object] = {
        "rulings": [
            {"field": "title", "choice": title, "confidence": 0.8},
            {"field": "tags", "choice": tags, "confidence": 0.7},
        ]
    }
    if identity is not None:
        body["identity"] = identity
    return json.dumps(body, ensure_ascii=False)


class _Scripted:
    """按顺序给出答复的模型; 记下被调用的次数."""

    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.calls = 0

    def model(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            text = self.answers.pop(0)
            if text is None:
                raise RuntimeError("request failed")
            return ModelResponse(parts=[TextPart(text)])

        return FunctionModel(respond)


def _adjudicator(scripted: _Scripted, store: RulingStore | None, signature: CallSignature = SIG) -> LLMAdjudicator:
    adjudicator = LLMAdjudicator(scripted.model(), rate_limit=1000)
    adjudicator.keep_rulings(store, signature)
    return adjudicator


def _rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM rulings ORDER BY id").fetchall()
    finally:
        conn.close()


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[RulingStore]:
    s = RulingStore(tmp_path / "llm_rulings.db")
    yield s
    await s.close()


@pytest.mark.asyncio
async def test_same_input_reuses_kept_answer_without_calling_model(
    store: RulingStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.llm.rulings.get_task_id", lambda: 42)
    scripted = _Scripted(_answer("nfo", "union"), _answer("online", "online"))
    adjudicator = _adjudicator(scripted, store)

    with ruling_scope(media_file_id=7):
        first = await adjudicator.adjudicate("ABC-123", CONFLICTS)
    second = await adjudicator.adjudicate("ABC-123", CONFLICTS)

    assert scripted.calls == 1
    assert {f: r.choice for f, r in first.items()} == {F.TITLE: Choice.NFO, F.TAGS: Choice.UNION}
    assert {f: (r.choice, r.confidence) for f, r in second.items()} == {
        f: (r.choice, r.confidence) for f, r in first.items()
    }
    [row] = _rows(tmp_path / "llm_rulings.db")
    assert row["model"] == "claude_cli/opus"
    assert row["params"] == "{}"
    assert row["kind"] == "fields"
    assert json.loads(row["fields"]) == ["title", "tags"]
    assert row["number"] == "ABC-123"
    assert row["media_file_id"] == 7
    assert row["metadata_id"] is None
    assert row["task_id"] == 42
    assert row["prompt_version"] == PROMPT_VERSION
    assert row["code_version"]
    assert row["superseded_by"] is None
    # 只存提示词的哈希, 不存原文.
    assert len(row["system_hash"]) == 64 and len(row["user_hash"]) == 64


@pytest.mark.asyncio
async def test_changed_input_or_model_asks_again(store: RulingStore) -> None:
    scripted = _Scripted(_answer(), _answer(), _answer())
    await _adjudicator(scripted, store).adjudicate("ABC-123", CONFLICTS)

    # 输入变了 (网上标题换了写法): 键变, 重问.
    changed = [compare_field(F.TITLE, "中文标题", "別のタイトル"), CONFLICTS[1]]
    await _adjudicator(scripted, store).adjudicate("ABC-123", changed)
    # 模型换了: 键变, 重问.
    await _adjudicator(scripted, store, CallSignature(model="claude_cli/sonnet")).adjudicate("ABC-123", CONFLICTS)

    assert scripted.calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kept", "current", "asked"),
    [
        ("claude_cli/claude-opus-5-5", "claude_cli/claude-opus-5-6", 1),
        ("claude_cli/claude-opus-5-5", "claude_cli/claude-opus-latest", 1),
        ("claude_cli/claude-opus-5-5", "claude_cli/claude-sonnet-5-6", 2),
        ("anthropic/claude-opus-5-5", "claude_cli/claude-opus-5-5", 2),
        ("chat/qwen3:14b", "chat/qwen3:30b", 2),
    ],
)
async def test_kept_answer_survives_a_model_version_upgrade(
    store: RulingStore, kept: str, current: str, asked: int
) -> None:
    """同一接口、同一档 Claude 换型号版本: 沿用旧答复; 换档、换接口、换别家模型: 重问."""
    scripted = _Scripted(_answer("nfo"), _answer("online"))
    await _adjudicator(scripted, store, CallSignature(model=kept)).adjudicate("ABC-123", CONFLICTS)
    after = await _adjudicator(scripted, store, CallSignature(model=current)).adjudicate("ABC-123", CONFLICTS)
    assert scripted.calls == asked
    assert after[F.TITLE].choice is (Choice.NFO if asked == 1 else Choice.ONLINE)


@pytest.mark.asyncio
async def test_version_upgrade_reuses_the_newest_kept_answer(store: RulingStore) -> None:
    """强制重问过的, 换型号版本后沿用的是新答复, 不是被它取代的那条."""
    scripted = _Scripted(_answer("nfo"), _answer("online"))
    old = _adjudicator(scripted, store, CallSignature(model="claude_cli/claude-opus-5-5"))
    await old.adjudicate("ABC-123", CONFLICTS)
    with ruling_scope(force=True):
        await old.adjudicate("ABC-123", CONFLICTS)
    upgraded = _adjudicator(scripted, store, CallSignature(model="claude_cli/claude-opus-latest"))
    assert (await upgraded.adjudicate("ABC-123", CONFLICTS))[F.TITLE].choice is Choice.ONLINE
    assert scripted.calls == 2


@pytest.mark.asyncio
async def test_force_asks_again_appends_and_keeps_old(store: RulingStore, tmp_path: Path) -> None:
    scripted = _Scripted(_answer("nfo", "union"), _answer("online", "nfo"))
    adjudicator = _adjudicator(scripted, store)
    await adjudicator.adjudicate("ABC-123", CONFLICTS)

    with ruling_scope(force=True):
        forced = await adjudicator.adjudicate("ABC-123", CONFLICTS)
    after = await adjudicator.adjudicate("ABC-123", CONFLICTS)

    assert scripted.calls == 2
    assert forced[F.TITLE].choice is Choice.ONLINE
    # 之后不强制时复用的是新答复.
    assert after[F.TITLE].choice is Choice.ONLINE
    old, new = _rows(tmp_path / "llm_rulings.db")
    assert old["key"] == new["key"]
    assert old["superseded_by"] == new["id"]
    assert new["superseded_by"] is None
    assert json.loads(old["response"])["rulings"][0]["choice"] == "nfo"


@pytest.mark.asyncio
async def test_failed_forced_request_keeps_previous_answer_current(store: RulingStore, tmp_path: Path) -> None:
    scripted = _Scripted(_answer("nfo", "union"), None)
    adjudicator = _adjudicator(scripted, store)
    await adjudicator.adjudicate("ABC-123", CONFLICTS)

    with ruling_scope(force=True):
        forced = await adjudicator.adjudicate("ABC-123", CONFLICTS)

    assert all(r.failed for r in forced.values())
    [row] = _rows(tmp_path / "llm_rulings.db")
    assert row["superseded_by"] is None
    assert (await adjudicator.adjudicate("ABC-123", CONFLICTS))[F.TITLE].choice is Choice.NFO
    assert scripted.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "我觉得应该用 nfo",
        "",
        json.dumps(
            {
                "rulings": [
                    {"field": "title", "choice": "undecided", "confidence": 0, "reason": "I can't help with that"}
                ]
            }
        ),
    ],
)
async def test_unusable_answers_are_not_kept(store: RulingStore, tmp_path: Path, bad: str) -> None:
    # 坏答复后会拆组重问; 每次请求都给坏答复, 一条也不留.
    scripted = _Scripted(*([bad] * 6))
    await _adjudicator(scripted, store).adjudicate("ABC-123", CONFLICTS[:1])

    assert scripted.calls >= 1
    assert not (tmp_path / "llm_rulings.db").exists() or _rows(tmp_path / "llm_rulings.db") == []


@pytest.mark.asyncio
async def test_attach_scope_metadata_fills_entry_id_for_this_run_only(store: RulingStore, tmp_path: Path) -> None:
    scripted = _Scripted(_answer(), _answer())
    adjudicator = _adjudicator(scripted, store)
    await adjudicator.adjudicate("XYZ-001", CONFLICTS)  # 别的上下文记下的一条
    with ruling_scope(media_file_id=3):
        await adjudicator.adjudicate("ABC-123", CONFLICTS)
        await attach_scope_metadata(99)
    await attach_scope_metadata(100)  # 不在上下文里: 什么也不做

    other, mine = _rows(tmp_path / "llm_rulings.db")
    assert other["metadata_id"] is None
    assert mine["metadata_id"] == 99


@pytest.mark.asyncio
async def test_without_store_every_request_calls_model() -> None:
    scripted = _Scripted(_answer(), _answer())
    adjudicator = _adjudicator(scripted, None)
    await adjudicator.adjudicate("ABC-123", CONFLICTS)
    await adjudicator.adjudicate("ABC-123", CONFLICTS)
    assert scripted.calls == 2


@pytest.mark.asyncio
async def test_base_url_credentials_never_stored_in_plain_text(store: RulingStore, tmp_path: Path) -> None:
    secret_url = "https://alice:S3cretPass@gw.example:8443/v1?key=SK-QUERY-SECRET#frag"
    api = NfoImportConfig(provider=NfoLlmProvider.API, model="m1", base_url=secret_url, api_key="SK-API-SECRET")
    scripted = _Scripted(_answer(), _answer())
    await _adjudicator(scripted, store, call_signature(api)).adjudicate("ABC-123", CONFLICTS)
    await store.close()

    [row] = _rows(tmp_path / "llm_rulings.db")
    assert json.loads(row["params"]) == {"base_url": "https://gw.example:8443/v1"}
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("llm_rulings.db*"))
    for secret in (b"alice", b"S3cretPass", b"SK-QUERY-SECRET", b"SK-API-SECRET"):
        assert secret not in raw
    # 凭据不同 = 不同的接口身份: 不复用.
    other = NfoImportConfig(
        provider=NfoLlmProvider.API, model="m1", base_url="https://bob:x@gw.example:8443/v1", api_key="SK-API-SECRET"
    )
    await _adjudicator(scripted, store, call_signature(other)).adjudicate("ABC-123", CONFLICTS)
    assert scripted.calls == 2


def test_redact_url() -> None:
    assert redact_url("") == ""
    assert redact_url("https://api.example.com/v1") == "https://api.example.com/v1"
    assert redact_url("http://u:p@10.0.0.2:8080/x?token=t#f") == "http://10.0.0.2:8080/x"
    assert redact_url("http://u:p@[::1]:11434/v1") == "http://[::1]:11434/v1"


def test_call_signature_has_no_secret() -> None:
    cli = NfoImportConfig(provider=NfoLlmProvider.CLAUDE_CLI, model="opus")
    assert call_signature(cli) == CallSignature(model="claude_cli/opus")
    api = NfoImportConfig(provider=NfoLlmProvider.API, model="m1", base_url="https://x.example/v1", api_key="SECRET")
    sig = call_signature(api)
    assert sig.model.endswith("/m1")
    assert sig.params == {"base_url": "https://x.example/v1"}
    assert "SECRET" not in sig.model + sig.params_json()


def test_answer_model_picks_main_model() -> None:
    result = {
        "modelUsage": {
            "claude-haiku-x": {"outputTokens": 5},
            "claude-opus-5-5": {"outputTokens": 300},
        }
    }
    assert answer_model(result) == "claude-opus-5-5"
    assert answer_model({}) is None
    assert answer_model(None) is None


def test_scrape_payload_readjudicate_is_off_and_hidden_by_default() -> None:
    payload = ScrapePayload(number="ABC-123")
    assert payload.readjudicate is False
    assert "readjudicate" not in payload.model_dump()
    assert ScrapePayload(number="ABC-123", readjudicate=True).model_dump()["readjudicate"] is True


@pytest.mark.asyncio
async def test_single_choice_unmask_answer_is_reused_without_asking(store: RulingStore) -> None:
    """(fork) 旧格式 (一题只回一个答案) 的留存当作那个候选的分数, 不重问; 当时答 null 的题照新格式问; 强制重新裁决全部重问."""
    record = _unmask_record("女子●生と女子●生")
    questions = build_questions([record])
    old = json.dumps(
        {"rulings": [{"id": 1, "choice": "校", "confidence": 0.55}, {"id": 2, "choice": None, "confidence": 0.2}]},
        ensure_ascii=False,
    )
    new = json.dumps({"rulings": [{"id": 2, "scores": {"高": 0.9}}]}, ensure_ascii=False)
    scripted = _Scripted(old, new, _answer_unmask({"中": 0.1}))
    adjudicator = _adjudicator(scripted, store)
    user = build_user_prompt("ABC-123", "片名", questions)
    await adjudicator._ask_kept(
        "ABC-123", SINGLE_CHOICE_PROMPT, user, fields=["unmask"], kind="unmask", accept=lambda _: True
    )

    first = await adjudicator.adjudicate_unmask("ABC-123", "片名", questions)
    again = await adjudicator.adjudicate_unmask("ABC-123", "片名", questions)

    assert first is not None and again is not None
    assert {k: v.scores for k, v in first.items()} == {1: {"校": 0.55}, 2: {"高": 0.9}}
    assert again == first and scripted.calls == 2
    with ruling_scope(force=True):
        forced = await adjudicator.adjudicate_unmask("ABC-123", "片名", questions)
    assert forced is not None and forced[1].scores == {"中": 0.1} and scripted.calls == 3


def _unmask_record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=F.TITLE, original=value, restored=restored, spans=spans)


def _answer_unmask(scores: dict[str, float]) -> str:
    return json.dumps({"rulings": [{"id": 1, "scores": scores}]}, ensure_ascii=False)
