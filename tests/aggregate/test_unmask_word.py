"""全库同一打码: 键、全库人工判定; 大模型照旧逐部问 (假裁决器)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskSpan, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import UnmaskQuestion, UnmaskRuling, resolve_with_llm
from amane.aggregate.unmask_word import WordDecision, apply_word_decisions, keep_filled, word_key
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


class _Asker:
    """逐部作答的假裁决器: 记下每次的题 (测「有键的处也逐部、带上下文问」)."""

    def __init__(self) -> None:
        self.per_film: list[Sequence[UnmaskQuestion]] = []

    async def adjudicate_unmask(
        self,
        number: str,
        title: str,
        questions: Sequence[UnmaskQuestion],
        asked_with: Sequence[UnmaskQuestion] = (),
    ) -> dict[int, UnmaskRuling] | None:
        self.per_film.append(questions)
        return {q.id: UnmaskRuling(id=q.id, scores={q.options[-1]: 0.99}) for q in questions}


@pytest.mark.asyncio
async def test_keyed_spans_are_still_asked_per_film_with_their_context() -> None:
    """全库判定只由人定: 有键的处大模型照旧逐部问, 题面带这部的上下文 (同一组候选在不同片里该填的字不同)."""
    record = _record("女子●生と女子●生")
    assert all(word_key(span) is not None for span in record.spans)
    asker = _Asker()
    [out], stats = await resolve_with_llm(asker, "ABC-1", "", [record], 0.7)
    [questions] = asker.per_film
    assert [q.window for q in questions] == ["女子●生と女子●生"] * 2
    assert stats.asked == 2 and all(s.method is UnmaskMethod.LLM and not s.by_word for s in out.spans)


def _one(status: UnmaskStatus, fill: str | None, method: UnmaskMethod | None, original: str = "甲乙●丁") -> FieldUnmask:
    span = UnmaskSpan(start=2, end=3, masked="●", context="", status=status, fill=fill, method=method)
    restored = original.replace("●", fill) if fill else original
    return FieldUnmask(field=MetadataField.PLOT, original=original, restored=restored, spans=[span])


@pytest.mark.parametrize("status", [UnmaskStatus.KEPT, UnmaskStatus.REVIEW])
@pytest.mark.parametrize("method", [UnmaskMethod.LEXICON, UnmaskMethod.SOURCE, UnmaskMethod.LLM])
def test_filled_span_is_not_masked_again(status: UnmaskStatus, method: UnmaskMethod) -> None:
    old = _one(UnmaskStatus.APPLIED, "丙", method)
    [kept] = keep_filled([_one(status, None, None)], [old], {})
    assert kept.restored == "甲乙丙丁"
    assert kept.spans == old.spans


@pytest.mark.parametrize(
    ("new", "old"),
    [
        (_one(UnmaskStatus.APPLIED, "戊", UnmaskMethod.SOURCE), _one(UnmaskStatus.APPLIED, "丙", UnmaskMethod.LEXICON)),
        (_one(UnmaskStatus.KEPT, None, UnmaskMethod.MANUAL), _one(UnmaskStatus.APPLIED, "丙", UnmaskMethod.LEXICON)),
        (_one(UnmaskStatus.REVIEW, None, None), _one(UnmaskStatus.APPLIED, "丙", UnmaskMethod.MANUAL)),
        (_one(UnmaskStatus.REVIEW, None, None), _one(UnmaskStatus.KEPT, None, None)),
        (_one(UnmaskStatus.REVIEW, None, None), _one(UnmaskStatus.APPLIED, "丙", UnmaskMethod.LEXICON, "甲乙●戊")),
    ],
    ids=["new-fill-wins", "kept-by-hand", "manual-fill-withdrawn", "was-not-filled", "original-changed"],
)
def test_filled_span_is_not_carried_over(new: FieldUnmask, old: FieldUnmask) -> None:
    assert keep_filled([new], [old], {}) == [new]


@pytest.mark.parametrize("decision", [WordDecision(A.KEEP_MASKED), WordDecision(A.FILL, "甲丁")])
def test_filled_span_does_not_override_a_library_wide_decision(decision: WordDecision) -> None:
    """规则改了候选后全库判定按新键查不到: 旧填字也不能盖过人定的."""
    old = _one(UnmaskStatus.APPLIED, "丙", UnmaskMethod.LLM)
    old.spans[0].options, old.spans[0].words = ["丙", "丁"], ["甲丙", "甲丁"]
    new = _one(UnmaskStatus.KEPT, None, None)
    assert keep_filled([new], [old], {"甲丁/甲丙": decision}) == [new]
    assert keep_filled([new], [old], {"乙丁/乙丙": decision})[0].restored == "甲乙丙丁"


def test_filled_span_with_a_gap_between_masks_is_not_carried_over() -> None:
    gap = UnmaskSpan(start=1, end=4, masked="●●", context="", status=UnmaskStatus.REVIEW)
    new = FieldUnmask(field=MetadataField.PLOT, original="甲● ●乙", restored="甲● ●乙", spans=[gap])
    filled = gap.model_copy(update={"status": UnmaskStatus.APPLIED, "fill": "丙丁", "method": UnmaskMethod.SOURCE})
    old = new.model_copy(update={"restored": "甲丙 丁乙", "spans": [filled]})
    assert keep_filled([new], [old], {}) == [new]
