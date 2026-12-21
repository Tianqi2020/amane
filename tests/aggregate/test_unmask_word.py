"""全库同一打码只定一次: 键、全库人工判定、按键问一次大模型 (假裁决器)、答复解析."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskSpan, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import UnmaskQuestion, UnmaskRuling, resolve_with_llm
from amane.aggregate.unmask_word import (
    WordAnswer,
    WordDecision,
    apply_word_decisions,
    build_word_prompt,
    parse_word_answer,
    word_key,
)
from amane.enums import MetadataField, UnmaskDecisionAction

A = UnmaskDecisionAction


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


def _span(options: list[str], words: list[str], status: UnmaskStatus = UnmaskStatus.REVIEW) -> UnmaskSpan:
    return UnmaskSpan(start=2, end=3, masked="●", context="", status=status, options=options, words=words)


@pytest.mark.parametrize(
    ("options", "words", "expected"),
    [
        (["高", "校"], ["女子高生", "女子校生"], "女子校生/女子高生"),  # 排序后相连, 与顺序无关
        (["校", "高"], ["女子校生", "女子高生"], "女子校生/女子高生"),
        (["校"], ["女子校生"], None),  # 只有一个候选: 不是「几个词都能填」
        (["校", "高"], [], None),  # 没有整词 (来源写法不一等)
        (["校", "高"], ["女子校生", "女子校生"], None),  # 重复
        (["校", "高", "中"], ["女子校生", "女子高生"], None),  # 对不齐
        (["校", "高"], ["女子/校生", "女子高生"], None),  # 整词里有分隔符
        (["校", "高"], ["", "女子高生"], None),
    ],
)
def test_word_key(options: list[str], words: list[str], expected: str | None) -> None:
    assert word_key(_span(options, words)) == expected


def test_real_ambiguous_span_carries_aligned_words() -> None:
    [span] = [s for s in _record("女子●生と").spans if s.status is UnmaskStatus.REVIEW]
    assert len(span.words) == len(span.options) >= 2
    assert word_key(span) is not None


@pytest.mark.parametrize(
    ("decision", "status", "fill", "reason_tail"),
    [
        (WordDecision(A.FILL, "女子高生"), UnmaskStatus.APPLIED, "高", "全库同一打码)"),
        (WordDecision(A.KEEP_MASKED), UnmaskStatus.KEPT, None, "全库同一打码)"),
        (WordDecision(A.FILL, "女子大生"), UnmaskStatus.REVIEW, None, ""),  # 候选里没有这个词: 不套
        (WordDecision(A.FILL, None), UnmaskStatus.REVIEW, None, ""),
        (WordDecision(A.SKIP_CATEGORY), UnmaskStatus.REVIEW, None, ""),  # 标签用的动作: 不套
    ],
)
def test_apply_word_decisions(decision: WordDecision, status: UnmaskStatus, fill: str | None, reason_tail: str) -> None:
    record = FieldUnmask(
        field=MetadataField.TITLE,
        original="女子●生",
        restored="女子●生",
        spans=[_span(["校", "高"], ["女子校生", "女子高生"])],
    )
    [out] = apply_word_decisions([record], {"女子校生/女子高生": decision})
    [span] = out.spans
    assert (span.status, span.fill) == (status, fill)
    assert out.restored == ("女子高生" if fill else "女子●生")
    if status is not UnmaskStatus.REVIEW:
        assert span.method is UnmaskMethod.MANUAL and span.by_word and span.reason.endswith(reason_tail)
    else:
        assert out is record  # 没套上的记录原样返回


def test_apply_word_decisions_leaves_decided_spans() -> None:
    """单部判定已套过 (不再待审) 的处不受全库判定影响."""
    kept = _span(["校", "高"], ["女子校生", "女子高生"], UnmaskStatus.KEPT)
    record = FieldUnmask(field=MetadataField.TITLE, original="女子●生", restored="女子●生", spans=[kept])
    [out] = apply_word_decisions([record], {"女子校生/女子高生": WordDecision(A.FILL, "女子高生")})
    assert out.spans == [kept]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            '{"choice": "女子高生", "confidence": 0.8, "reason": "常见"}',
            WordAnswer(choice="女子高生", confidence=0.8, reason="常见"),
        ),
        ('<think>x</think>答: {"choice": null, "confidence": 0.1}', WordAnswer(choice=None, confidence=0.1)),
        ('{"choice": "女子大生", "confidence": 0.9}', WordAnswer(choice=None, confidence=0, reason="答案不在候选词里")),
        ('{"choice": "女子高生", "confidence": 3}', None),  # 把握度超出 0..1
        ("我不能回答", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_word_answer(text: str | None, expected: WordAnswer | None) -> None:
    assert parse_word_answer(text, ["女子校生", "女子高生"]) == expected


def test_word_prompt_has_only_the_sorted_words() -> None:
    assert build_word_prompt(["女子高生", "女子校生"]) == build_word_prompt(["女子校生", "女子高生"])
    assert "●" not in build_word_prompt(["女子高生", "女子校生"])


class _WordAsker:
    """能按键作答的假裁决器; 逐部的题一律记下 (测「有键的处不逐部问」)."""

    def __init__(self, answer: WordAnswer | None) -> None:
        self.answer = answer
        self.words: list[list[str]] = []
        self.per_film: list[Sequence[UnmaskQuestion]] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.per_film.append(questions)
        return {q.id: UnmaskRuling(id=q.id, choice=q.options[0], confidence=0.99) for q in questions}

    async def adjudicate_unmask_word(self, number: str, words: Sequence[str]) -> WordAnswer | None:
        self.words.append(list(words))
        return self.answer


@pytest.mark.parametrize(
    ("answer", "applied", "failed"),
    [
        (WordAnswer(choice="女子高生", confidence=0.9, reason="常见"), 2, 0),
        (WordAnswer(choice="女子高生", confidence=0.5), 0, 0),  # 把握度不够: 仍待审, 不逐部问
        (WordAnswer(choice=None, confidence=0.2), 0, 0),  # 定不了: 仍待审, 不逐部问
        (None, 0, 2),  # 没问成: 仍待审, 不改为逐部问
    ],
)
@pytest.mark.asyncio
async def test_resolve_asks_each_word_key_once(answer: WordAnswer | None, applied: int, failed: int) -> None:
    record = _record("女子●生と女子●生")
    asker = _WordAsker(answer)
    [out], stats = await resolve_with_llm(asker, "ABC-1", "", [record], 0.7)
    assert len(asker.words) == 1 and asker.per_film == []
    assert (stats.words, stats.adopted, stats.failed) == (1, applied, failed)
    picked = [s for s in out.spans if s.status is UnmaskStatus.APPLIED]
    assert len(picked) == applied
    assert all(s.method is UnmaskMethod.LLM and s.by_word and s.fill == "高" for s in picked)
    if applied:
        assert out.restored == "女子高生と女子高生"


@pytest.mark.asyncio
async def test_resolve_keeps_last_answer_when_the_word_question_fails() -> None:
    """这次没问成 (离线重算没有留存等): 原文与候选没变的处沿用这部上次大模型的答案."""
    record = _record("女子●生")
    [span] = record.spans
    prior = record.model_copy(
        update={
            "spans": [
                span.model_copy(
                    update={"status": UnmaskStatus.APPLIED, "fill": "校", "method": UnmaskMethod.LLM, "confidence": 0.9}
                )
            ]
        }
    )
    [out], stats = await resolve_with_llm(_WordAsker(None), "ABC-1", "", [record], 0.7, [prior])
    assert (out.spans[0].fill, stats.cached) == ("校", 1)


@pytest.mark.asyncio
async def test_spans_without_a_word_key_are_still_asked_per_film() -> None:
    span = UnmaskSpan(start=0, end=1, masked="●", context="", status=UnmaskStatus.REVIEW, options=["校", "高"])
    record = FieldUnmask(field=MetadataField.TITLE, original="●", restored="●", spans=[span])
    asker = _WordAsker(WordAnswer(choice="女子高生", confidence=0.9))
    [out], stats = await resolve_with_llm(asker, "ABC-1", "", [record], 0.7)
    assert asker.words == [] and len(asker.per_film) == 1
    assert (out.restored, stats.asked) == ("校", 1)
