"""清单 A-32 (用户 12-30, Q406): 没有来源明文时, 词表唯一 / 上下文 / 规则 / 同片证据选出的字不再直接填, 作参考交大模型判.
来源明文照旧直接填 (用户 12-27 选「保持直接填」). 这里用真函数, 测「不直接填」本身; 测各规则选了哪个字的用例用
``tests/aggregate/unmask_picks.py`` 里把参考字当选定字的包装."""

from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import (
    FieldUnmask,
    UnmaskMethod,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    unmask_text,
)
from amane.aggregate.unmask_guards import ASK_REFERENCE_REASON, asks_reference
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    askable,
    build_questions,
    is_reference_held,
    resolve_with_llm,
)
from amane.aggregate.unmask_word import keep_filled
from amane.enums import MetadataField

S = UnmaskStatus
M = UnmaskMethod
DEFAULT = UnmaskOptions()


@pytest.mark.parametrize(
    ("value", "method", "pick"),
    [
        ("痴●電車", M.LEXICON, "漢"),  # 词表唯一
        ("●っ払うと", M.CONTEXT, "酔"),  # 按紧邻汉字选出
        ("強●魔に襲われた", M.RULE, "姦"),  # 右侧上下文规则
    ],
)
def test_pick_without_source_is_only_a_reference(value: str, method: UnmaskMethod, pick: str) -> None:
    got, [span] = unmask_text(value, {}, DEFAULT)
    assert got == value  # 值里不填, 仍是打码
    assert span.status is S.REVIEW and span.fill is None and span.method is method
    assert span.suggestion == pick and asks_reference(span.reason)
    assert askable(span)  # 只有一个候选也问大模型


def test_same_film_evidence_is_only_a_reference() -> None:
    pool = {"dmm.plot": "彼女の幼さの残る笑顔が素敵"}
    got, [span] = unmask_text("●さの残る笑顔", {}, DEFAULT, pool=pool)
    assert got == "●さの残る笑顔"
    assert span.status is S.REVIEW and span.method is M.EVIDENCE and span.fill is None
    assert span.suggestion == "幼" and span.options == ["幼", "犯"]
    assert span.sources == {"dmm.plot": "幼"}  # 证据留在记录里
    assert askable(span)  # 证据的待审带着来源, 仍要问
    # 没有这个标记的「来源之间写法不一」带 sources 的不问.
    assert not askable(span.model_copy(update={"reason": "来源之间写法不一"}))


def test_source_plain_text_is_still_filled_directly() -> None:
    got, [span] = unmask_text("凌●された人妻", {"javbus": "凌辱された人妻"}, DEFAULT)
    assert got == "凌辱された人妻"
    assert span.status is S.APPLIED and span.method is M.SOURCE and span.fill == "辱"


def test_lexicon_auto_off_goes_to_review_without_asking_the_model() -> None:
    got, [span] = unmask_text("痴●電車", {}, UnmaskOptions(lexicon_auto=False))
    assert got == "痴●電車" and span.status is S.REVIEW
    assert not asks_reference(span.reason) and not askable(span)


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, DEFAULT)
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


class _Asker:
    def __init__(self, scores: dict[str, float] | None) -> None:
        self.scores = scores
        self.asked: list[Sequence[UnmaskQuestion]] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.asked.append(questions)
        if self.scores is None:
            return None
        return {q.id: UnmaskRuling(id=q.id, scores=self.scores, reason="上下文") for q in questions}


@pytest.mark.asyncio
async def test_model_decides_the_reference_pick() -> None:
    record = _record("痴●電車で")
    [question] = build_questions([record])
    assert question.options == ("漢",) and question.window == "痴●電車で"
    asker = _Asker({"漢": 0.95})
    [done], stats = await resolve_with_llm(asker, "ABC-1", "痴●電車で", [record], 0.8)
    [span] = done.spans
    assert done.restored == "痴漢電車で"
    assert (span.status, span.fill, span.method, span.confidence) == (S.APPLIED, "漢", M.LLM, 0.95)
    assert span.asked_context == "痴●電車で" and stats.asked == 1 and stats.adopted == 1


@pytest.mark.asyncio
async def test_model_can_overrule_the_reference_pick() -> None:
    """模型认为候选里没有对的字 (候选外的字打高分): 不填, 仍待审."""
    record = _record("痴●電車で")
    [done], _ = await resolve_with_llm(_Asker({"漢": 0.1, "女": 0.9}), "ABC-1", "", [record], 0.8)
    assert done.restored == "痴●電車で" and done.spans[0].status is S.REVIEW


@pytest.mark.asyncio
async def test_failed_request_leaves_the_span_pending() -> None:
    record = _record("痴●電車で")
    [done], stats = await resolve_with_llm(_Asker(None), "ABC-1", "", [record], 0.8)
    assert done.restored == "痴●電車で" and done.spans[0].status is S.REVIEW
    assert stats.failed == 1 and done.pending == 1


def _filled(method: UnmaskMethod, fill: str = "漢") -> FieldUnmask:
    span = UnmaskSpan(
        start=1, end=2, masked="●", context="", status=S.APPLIED, fill=fill, method=method, options=[fill]
    )
    return FieldUnmask(field=MetadataField.TITLE, original="痴●電車", restored="痴漢電車", spans=[span])


@pytest.mark.parametrize("method", [M.LEXICON, M.CONTEXT, M.RULE, M.EVIDENCE])
def test_old_rule_fill_is_carried_over_and_marked_for_review(method: UnmaskMethod) -> None:
    """库里以前直接填的 (词表 / 上下文 / 规则 / 证据): 重算时沿用旧字 (不退回打码), 算「待模型复核」."""
    [out] = keep_filled([_record("痴●電車")], [_filled(method)], {})
    assert out.restored == "痴漢電車" and out.spans[0].method is method and is_reference_held(out.spans[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [M.LEXICON, M.CONTEXT, M.RULE, M.EVIDENCE])
async def test_old_rule_fill_is_asked_and_follows_the_model(method: UnmaskMethod) -> None:
    held = _filled(method)
    [done], stats = await resolve_with_llm(_Asker({"漢": 0.95}), "ABC-1", "", [held], 0.8, fresh=[_record("痴●電車")])
    assert done.restored == "痴漢電車" and done.spans[0].method is M.LLM and stats.asked == 1
    # 模型说都不对 (分低于下限): 值里仍留旧字, 记录改待审
    [done], _ = await resolve_with_llm(_Asker({"漢": 0.1}), "ABC-1", "", [held], 0.8, fresh=[_record("痴●電車")])
    assert done.restored == "痴漢電車" and done.spans[0].status is S.REVIEW and done.spans[0].fill == "漢"
    # 请求失败 / 没答: 保留旧字
    [done], _ = await resolve_with_llm(_Asker(None), "ABC-1", "", [held], 0.8, fresh=[_record("痴●電車")])
    assert done.restored == "痴漢電車"


@pytest.mark.parametrize("method", [M.LLM, M.SOURCE])
def test_old_model_and_source_fills_are_still_carried_over(method: UnmaskMethod) -> None:
    [out] = keep_filled([_record("痴●電車")], [_filled(method)], {})
    assert out.restored == "痴漢電車" and out.spans[0].method is method


def test_reference_reason_is_not_in_the_refusal_reasons() -> None:
    from amane.aggregate.unmask_guards import REASONS

    assert ASK_REFERENCE_REASON not in REASONS
