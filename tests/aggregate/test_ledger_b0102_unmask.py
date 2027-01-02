"""(fork) 打码还原台账验收: 大模型只在门槛规则下填字, 单一第三方站的类别不直接采用, 清单 A-32 的出题口径."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, UnmaskStatus, load_lexicon, unmask_text
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    build_questions,
    parse_rulings,
    pick,
    resolve_with_llm,
)
from amane.aggregate.unmask_tags import restore_censored_tags
from amane.config.manager import NfoImportConfig, UnmaskConfig
from amane.enums import MetadataField


def _record(value: str, options: UnmaskOptions | None = None) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, options or UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


class _Asker:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores
        self.asked: list[UnmaskQuestion] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling]:
        self.asked += questions
        return {q.id: UnmaskRuling(id=q.id, scores=self.scores, reason="上下文") for q in questions}


# ── 不变量 ①: 大模型只在用户定的门槛规则下填字 ────────────────────────────


@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ({"中": 0.9, "校": 0.85}, None),  # 两个以上达到门槛 → 待审 (用户 12-29)
        ({"中": 0.55, "校": 0.3}, "中"),  # 一个都没达到 → 取最高 (用户 12-29)
        ({"中": 0.9, "校": 0.1}, "中"),
        ({"中": 0.1, "校": 0.15}, None),  # 低于下限 0.2 → 待审 (用户 12-31)
        ({"中": 0.5, "校": 0.5}, None),  # 并列
        ({"中": 0.9, "别": 0.9}, None),  # 候选外的字高分
    ],
)
def test_q317_q586_pick_follows_the_user_rule(scores: dict[str, float], expected: str | None) -> None:
    """Q317 / Q586①."""
    picked = pick(scores, 0.8, ("中", "校"))
    assert (None if picked is None else picked[0]) == expected


def test_q317_partial_scores_count_as_unanswered() -> None:
    """Q317: 只给部分候选打分按没答."""
    [q] = build_questions([_record("女子●生")])
    assert parse_rulings('{"rulings": [{"id": 1, "scores": {"校": 0.9}}]}', [q]) == {}


@pytest.mark.parametrize("text", ["痴●電車", "強●魔の記録", "女子●生"])
def test_q406_no_lexicon_or_rule_choice_is_filled_without_the_model(text: str) -> None:
    """Q406 / A-32: 词表唯一、上下文、规则选出的字只作参考, 交大模型判."""
    record = _record(text)
    assert record.restored == text
    assert [s.status for s in record.spans] == [UnmaskStatus.REVIEW]
    assert len(build_questions([record])) == 1


@pytest.mark.parametrize("text", ["痴●電車", "強●魔の記録"])
def test_q406_lexicon_auto_off_still_asks_the_model_without_a_recommendation(text: str) -> None:
    """Q406 / A-32「不论有几个候选都交大模型定」: 关了推荐也要问, 只是不带参考."""
    record = _record(text, UnmaskOptions(lexicon_auto=False))
    assert record.restored == text
    questions = build_questions([record])
    assert len(questions) == 1
    assert questions[0].options
    assert (questions[0].reference, questions[0].basis) == ("", "")


@pytest.mark.asyncio
async def test_q406_lexicon_auto_off_fills_only_by_the_threshold_rule() -> None:
    record = _record("痴●電車", UnmaskOptions(lexicon_auto=False))
    [low], _ = await resolve_with_llm(_Asker({"漢": 0.1}), "AB-1", "t", [record], 0.8)
    assert (low.restored, low.spans[0].status) == ("痴●電車", UnmaskStatus.REVIEW)
    [high], _ = await resolve_with_llm(_Asker({"漢": 0.9}), "AB-1", "t", [record], 0.8)
    assert high.restored == "痴漢電車"


@pytest.mark.asyncio
async def test_q351_model_gets_the_whole_sentence_up_to_250_each_side_and_it_is_kept() -> None:
    """Q351 / A-32."""
    left, right = "あ" * 300, "い" * 300
    record = _record(f"前の文。{left}女子●生{right}。次の文")
    asker = _Asker({"中": 0.1, "校": 0.9, "高": 0.1})
    [out], _ = await resolve_with_llm(asker, "AB-1", "t", [record], 0.8)
    [q] = asker.asked
    before, after = q.window.split("●")
    assert len(before) <= 250 + len("女子")
    assert len(after) <= 250 + len("生")
    assert len(q.window) > 400
    assert out.spans[0].asked_context == q.window


# ── 不变量 ②: 单一第三方站的类别不直接采用 ────────────────────────────────


@pytest.mark.parametrize(
    ("sources", "status"),
    [
        (["javstash"], UnmaskStatus.REVIEW),
        (["javbus"], UnmaskStatus.REVIEW),
        (["r18dev"], UnmaskStatus.APPLIED),  # 用户 12-30: 官方和 r18dev 一家给了就补
        (["prestige"], UnmaskStatus.APPLIED),
        (["javbus", "javdb"], UnmaskStatus.APPLIED),
    ],
)
def test_q500_single_third_party_category_is_not_adopted(sources: list[str], status: UnmaskStatus) -> None:
    """Q500."""
    lexicon = load_lexicon()
    codes = {"レイプ": lexicon.censored_genres[0][0]}
    restore = restore_censored_tags([], {s: ["レイプ"] for s in sources}, codes, lexicon)
    assert restore is not None
    assert [item.status for item in restore.items] == [status]


def test_a32_source_plain_text_is_still_filled_directly() -> None:
    """清单 A-32 (用户 12-27「保持直接填」): 有来源明文的直接用, 不在「单一来源不采用」之列."""
    got, [span] = unmask_text("凌●された", {"javbus": "凌辱された"}, UnmaskOptions())
    assert (got, span.status) == ("凌辱された", UnmaskStatus.APPLIED)


def test_q352_defaults_use_the_previous_version_as_backup() -> None:
    """Q352 / Q539 (用户 12-30、12-31): 裁决默认「最新」主用、上一版备用; 打码还原备用 Sonnet."""
    ruling = NfoImportConfig()
    assert (ruling.model, ruling.fallback_model) == ("claude-opus-latest", "auto")
    assert UnmaskConfig().fallback_model == "claude-sonnet-5-5"
    assert (UnmaskConfig().min_confidence, UnmaskConfig().min_fill_confidence) == (0.8, 0.2)


def test_q524_official_series_writing_of_another_length_is_not_a_placeholder() -> None:
    """Q524 (用户 12-31): 系列名打码取同片官方站明文, 字数不同也直接用; 没有来源时仍是泛指占位."""
    masked, plain = "女子社員は、僕達の性処理●●。", "女子社員は、僕達の性処理ペット係。"
    got, [span] = unmask_text(masked, {"prestige": plain}, UnmaskOptions(), official_series=True)
    assert (got, span.status) == (plain, UnmaskStatus.APPLIED)
    got, [span] = unmask_text(masked, {}, UnmaskOptions(), official_series=True)
    assert (got, span.status) == (masked, UnmaskStatus.KEPT)


@pytest.mark.asyncio
async def test_q568_a_mask_without_candidates_is_still_asked() -> None:
    """Q568 / A-32: 零候选也交模型, 只问是不是审查打码."""
    record = _record("菅野●穂似の美少女")
    asker = _Asker({"保留原样": 0.9})
    [out], _ = await resolve_with_llm(asker, "AB-1", "t", [record], 0.8)
    assert [q.options for q in asker.asked] == [("保留原样",)]
    assert (out.restored, out.spans[0].status) == ("菅野●穂似の美少女", UnmaskStatus.KEPT)


def test_q596_fallback_words_give_the_model_something_to_choose() -> None:
    """Q596: 主词表没有词的处按备选词给候选."""
    [question] = build_questions([_record("赤毛の●毛少女")])
    assert {"剛", "陰"} <= set(question.options)
