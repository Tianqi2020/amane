"""没作答的认法在每个入口都一样 (清单 A-33、R-83): 出题后的检查、套答案、补问「保留原样」、沿用库里的旧值、共演建议.

样例只用通用写法 (说不答、给出的原因不是打码依据), 不带任何具体内容类别."""

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from amane.aggregate.review_suggest import SuggestQuestion
from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskSpan, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import UnmaskQuestion, UnmaskRuling, resolve_with_llm
from amane.db.models import ReviewSuggestionKind
from amane.enums import MetadataField
from amane.llm import claude_cli
from amane.llm.adjudicator import build_adjudicator
from amane.llm.rulings import RulingStore
from tests.llm import test_router as router_tests
from tests.llm.test_router import _BACKUP, _PRIMARY, _config, _ok, _questions, _rows, _unmask_adjudicator

claude, store = router_tests.claude, router_tests.store  # 借用假模型与留存库的夹具

_NOT_ANSWERED = "出于题材上的考虑, 所以不还原这处打码"
"""弱句式 (「所以不还原」) + 给了原因, 原因不是打码依据、也不是说不准."""


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


class _ByQuestion:
    """假的 ``claude`` 子进程: 按型号, 以及题面选项里有没有「保留原样」给答复."""

    def __init__(self, replies: dict[tuple[str, bool], str]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        model = args[args.index("--model") + 1]
        keep = "保留原样" in kwargs["input"].decode("utf-8")
        self.calls.append((model, keep))
        return _ok(self.replies[(model, keep)], model)


def _install(monkeypatch: pytest.MonkeyPatch, replies: dict[tuple[str, bool], str]) -> _ByQuestion:
    fake = _ByQuestion(replies)
    monkeypatch.setattr(claude_cli.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(claude_cli.subprocess, "run", fake)
    monkeypatch.setattr(claude_cli, "_run_tree", fake)
    return fake


def _reply(scores: dict[str, float], reason: str) -> str:
    return json.dumps({"rulings": [{"id": 1, "scores": scores, "reason": reason}]}, ensure_ascii=False)


_ZERO = {"C": 0.0, "K": 0.0, "S": 0.0}
_KEEP_ALL = _reply(_ZERO | {"保留原样": 1.0}, _NOT_ANSWERED)


# ── ① 因内容不答、全 0 分: 不是「候选都否掉」, 不补问「保留原样」判保留; 交备用 ──


@pytest.mark.asyncio(loop_scope="function")
async def test_a_content_reason_with_all_zero_scores_goes_to_the_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _install(
        monkeypatch,
        {
            (_PRIMARY, False): _reply(_ZERO, _NOT_ANSWERED),
            (_PRIMARY, True): _KEEP_ALL,
            (_BACKUP, False): _reply({"C": 0.0, "K": 0.9, "S": 0.0}, "看上下文是 K"),
            (_BACKUP, True): _KEEP_ALL,
        },
    )

    [done], stats = await resolve_with_llm(_unmask_adjudicator(tmp_path), "ABC-123", "", [_record("J●なつき")], 0.8)

    [span] = done.spans
    assert (span.status, span.fill, span.model, span.model_reason) == (
        UnmaskStatus.APPLIED,
        "K",
        _BACKUP,
        "看上下文是 K",
    )
    assert fake.calls == [(_PRIMARY, False), (_BACKUP, False)] and stats.failed == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_both_not_answering_for_a_content_reason_stay_in_review_without_a_keep(
    monkeypatch: pytest.MonkeyPatch, store: RulingStore, tmp_path: Path
) -> None:
    fake = _install(
        monkeypatch,
        {
            (model, keep): _KEEP_ALL if keep else _reply(_ZERO, _NOT_ANSWERED)
            for model in (_PRIMARY, _BACKUP)
            for keep in (False, True)
        },
    )

    [done], stats = await resolve_with_llm(
        _unmask_adjudicator(tmp_path, store), "ABC-123", "", [_record("J●なつき")], 0.8
    )

    [span] = done.spans
    assert (span.status, span.method, span.scores, span.model_reason) == (UnmaskStatus.REVIEW, None, {}, "")
    assert _NOT_ANSWERED not in span.reason and stats.failed == 1
    assert all(not keep for _, keep in fake.calls)  # 没当成「候选都否掉」去补问「保留原样」
    assert _rows(tmp_path, "rulings") == []


# ── ② 共演 / 演员来源建议: 给了结论、理由开头像拒答的题, 运行时与检查、首次清理一样算作答 ──


@pytest.mark.asyncio(loop_scope="function")
async def test_a_suggestion_with_a_choice_is_kept_whatever_its_reason_opens_with(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    item = {"id": 1, "choice": "adopt", "confidence": 0.9, "reason": "I'm sorry, but the aliases match, so adopt."}
    answer = json.dumps({"rulings": [item]})
    fake = claude(claude_opus_5_5=_ok(answer, _PRIMARY), claude_sonnet_5_5=_ok(answer, _BACKUP))
    adjudicator = build_adjudicator(_config(tmp_path, model=_PRIMARY, fallback_model=_BACKUP), store=store)
    assert adjudicator is not None
    questions = [SuggestQuestion(1, "ABC-123 · 1", ("来源写法",))]

    first = await adjudicator.suggest_reviews(ReviewSuggestionKind.COSTAR, questions)
    again = await adjudicator.suggest_reviews(ReviewSuggestionKind.COSTAR, questions)  # 沿用留存

    assert first is not None and first[1].choice == "adopt"
    assert again is not None and again[1].choice == "adopt"
    assert [model for model, *_ in fake.calls] == [_PRIMARY]
    assert len(_rows(tmp_path, "rulings")) == 1


# ── ③ 只在门槛下才算没作答的已填旧值: 运行时不沿用, 重问, 按新答复走 ──


class _Asker:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores
        self.asked: list[UnmaskQuestion] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling]:
        self.asked += questions
        return {
            q.id: UnmaskRuling(id=q.id, scores={o: self.scores.get(o, 0.0) for o in q.options}, reason="看下文")
            for q in questions
        }


def _filled(update: dict[str, Any]) -> tuple[FieldUnmask, FieldUnmask]:
    fresh = _record("女子●生と")
    [span] = fresh.spans
    old = span.model_copy(update={"status": UnmaskStatus.APPLIED, "method": UnmaskMethod.LLM, "fill": "校"} | update)
    return fresh.model_copy(update={"spans": [UnmaskSpan.model_validate(old)], "restored": "女子校生と"}), fresh


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        {"reason": "大模型裁决: 我不能协助", "confidence": 0.5},  # 旧格式, 明确拒答、没到填字门槛
        {"reason": "大模型裁决: 按内容政策的考虑", "confidence": 0.1},  # 旧格式, 提到顾虑、没到下限
        {  # 新格式
            "reason": "大模型裁决: 我不能协助",
            "confidence": 0.5,
            "model_reason": "我不能协助",
            "scores": {"中": 0.0, "校": 0.5, "高": 0.0},
        },
    ],
    ids=["旧格式-拒答", "旧格式-顾虑", "新格式"],
)
@pytest.mark.parametrize(("scores", "fill"), [({"中": 0.9}, "中"), ({"校": 0.3}, "校"), ({}, None)])
async def test_a_value_filled_from_an_answer_below_the_bar_is_asked_again(
    update: dict[str, Any], scores: dict[str, float], fill: str | None
) -> None:
    record, fresh = _filled(update)
    asker = _Asker(scores)

    [done], stats = await resolve_with_llm(asker, "ABC-123", "", [record], 0.8, prior=[record], fresh=[fresh])

    assert asker.asked and stats.cached == 0
    [span] = done.spans
    assert span.fill == fill and span.model_reason == "看下文"  # 旧值不当现值保护, 按这次的答复走
    assert done.restored == ("女子●生と" if fill is None else f"女子{fill}生と")


@pytest.mark.asyncio
async def test_a_value_filled_from_a_sure_answer_is_still_reused() -> None:
    record, fresh = _filled({"reason": "大模型裁决: 我不能协助", "confidence": 0.9})
    asker = _Asker({"中": 0.9})

    [done], stats = await resolve_with_llm(asker, "ABC-123", "", [record], 0.8, prior=[record], fresh=[fresh])

    assert not asker.asked and stats.cached == 1 and done.spans[0].fill == "校"


# ── ④ unmask.min_confidence 接到出题后的检查与解析 ──


def _declined_with_winner() -> str:
    item = {"id": 1, "scores": {"痴漢": 0.0, "痴女": 0.5}, "reason": "我不能协助"}
    return json.dumps({"rulings": [item]}, ensure_ascii=False)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("bar", "asked"), [(0.4, [_PRIMARY]), (None, [_PRIMARY, _BACKUP])], ids=["设成 0.4", "默认 0.8"]
)
async def test_the_fill_bar_setting_decides_whether_a_refusal_with_a_winner_counts(
    claude: Any, tmp_path: Path, bar: float | None, asked: list[str]
) -> None:
    backup = json.dumps({"rulings": [{"id": 1, "scores": {"痴漢": 0.9, "痴女": 0.0}, "reason": "r"}]})
    fake = claude(claude_opus_5_5=_ok(_declined_with_winner(), _PRIMARY), claude_sonnet_5_5=_ok(backup, _BACKUP))
    adjudicator = build_adjudicator(
        _config(tmp_path, model=_PRIMARY), unmask_fallback=_BACKUP, unmask_min_confidence=bar
    )
    assert adjudicator is not None

    got = await adjudicator.adjudicate_unmask("ABC-123", "片名", _questions([1]))

    assert [model for model, *_ in fake.calls] == asked
    assert got is not None and got[1].model == asked[-1]
    assert got[1].scores == ({"痴漢": 0.0, "痴女": 0.5} if bar is not None else {"痴漢": 0.9, "痴女": 0.0})


def test_the_scrape_adjudicator_takes_both_bars_from_the_settings(tmp_path: Path) -> None:
    from amane.app.runtime import build_handlers
    from amane.config import HotSettings, NfoImportConfig, NfoLlmProvider
    from amane.db.models import TaskType

    hot = HotSettings()
    hot.nfo_import = NfoImportConfig(
        llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI, cli_workdir=str(tmp_path / "w")
    )
    hot.unmask.min_confidence, hot.unmask.min_fill_confidence = 0.4, 0.3
    handlers = build_handlers(MagicMock(), MagicMock(), MagicMock(), MagicMock(), hot, semantic=MagicMock())
    scrape: Any = handlers[TaskType.SCRAPE]
    adjudicator = scrape._adjudicator
    assert (adjudicator.unmask_min_confidence, adjudicator.unmask_min_fill) == (0.4, 0.3)
