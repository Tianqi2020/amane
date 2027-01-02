"""清单 A-32 (用户 12-30, Q406): 没有来源明文时, 词表唯一 / 上下文 / 规则 / 同片证据选出的字不再直接填, 作参考交大模型判.
来源明文照旧直接填 (用户 12-27 选「保持直接填」). 这里用真函数, 测「不直接填」本身; 测各规则选了哪个字的用例用
``tests/aggregate/unmask_picks.py`` 里把参考字当选定字的包装."""

from collections.abc import Sequence

import pytest

from amane.aggregate import unmask_guards
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.unmask import (
    FieldUnmask,
    UnmaskMethod,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    _comparable,
    swap_masked_sources,
    unmask_metadata,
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


def test_question_carries_the_pick_and_its_basis() -> None:
    """A-32「把选择作为推荐, 让大模型审核」: 题面带上规则选的字和依据."""
    [question] = build_questions([_record("強●魔に襲われた")])
    assert question.reference == "姦" and "规则按上下文选出" in question.basis
    assert question.evidence == ""


def test_question_carries_the_same_film_evidence_text() -> None:
    pool = {"dmm.plot": "彼女の幼さの残る笑顔が素敵"}
    restored, spans = unmask_text("●さの残る笑顔", {}, DEFAULT, pool=pool)
    record = FieldUnmask(field=MetadataField.TITLE, original="●さの残る笑顔", restored=restored, spans=spans)
    [question] = build_questions([record])
    assert question.reference == "幼" and "同片别处" in question.basis and "dmm.plot" in question.basis
    assert question.evidence.startswith("dmm.plot: ") and "幼さの残る笑顔" in question.evidence


def test_evidence_pick_is_not_refused_by_the_fill_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q406 审核 6.4: 同片证据指向的字过防错限制, 否则永远问不了模型; 别的候选仍受限制."""
    monkeypatch.setattr(unmask_guards, "blocked_reason", lambda *args: unmask_guards.DOUBLED_REASON)
    pool = {"dmm.plot": "彼女の幼さの残る笑顔が素敵"}
    restored, [span] = unmask_text("●さの残る笑顔", {}, DEFAULT, pool=pool)
    record = FieldUnmask(field=MetadataField.TITLE, original="●さの残る笑顔", restored=restored, spans=[span])
    assert span.method is M.EVIDENCE and len(build_questions([record])) == 1


def test_reference_span_does_not_swap_the_source() -> None:
    """Q406 审核 6.3: 等模型判的处不触发换来源 (值仍是打码原文, 来源不变)."""
    value = "痴●電車で"
    meta = AggregatedMetadata(number="ABC-123", title=value)
    meta.field_sources["title"] = "dmm"
    raw = {"dmm": {"title": value}, "official": {"title": "痴漢電車で"}}
    restored, spans = unmask_text(value, {}, DEFAULT)
    record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)
    remaining, swaps = swap_masked_sources(meta, raw, [record], {MetadataField.TITLE: ["official"]}, lambda f, t: True)
    assert swaps == [] and remaining == [record] and meta.title == value


def test_maker_title_without_kana_is_compared_but_other_sites_are_not() -> None:
    """Q406 审核 3.2: 片商官网的标题常常全是汉字 (没有假名), 照认; javdb 的中文标题仍不认."""
    value = "凌●の宅配便"
    assert set(_comparable(value, {"official": "凌辱宅配便", "javdb": "凌辱宅配便"})) == {"official"}


def test_legacy_nfo_character_differing_from_the_reference_stays_masked() -> None:
    """Q406 审核 6.6: 旧 NFO 补的字与规则选的参考字不同, 等模型判的时间里显示打码, 不显示旧 NFO 的字."""
    meta = AggregatedMetadata(number="ABC-123", title="痴女電車で")
    meta.field_sources["title"] = "local_nfo"
    [result] = unmask_metadata(meta, {"local_nfo": {"title": "痴女電車で"}, "dmm": {"title": "痴●電車で"}}, DEFAULT)
    [span] = result.spans
    assert span.status is S.REVIEW and span.suggestion == "漢" and "女" in span.reason
    assert meta.title == "痴●電車で"


@pytest.mark.parametrize("nfo", ["痴女電車で", "痴漢電車で"])
def test_legacy_nfo_character_never_reaches_the_question(nfo: str) -> None:
    """Q406 第二轮复核 A: 旧 NFO 补了什么字 (与参考字同或不同) 都不进题面的推荐依据与证据."""
    meta = AggregatedMetadata(number="ABC-123", title=nfo)
    meta.field_sources["title"] = "local_nfo"
    [record] = unmask_metadata(meta, {"local_nfo": {"title": nfo}, "dmm": {"title": "痴●電車で"}}, DEFAULT)
    assert "旧 NFO" in record.spans[0].reason  # 记录里照样写明
    [question] = build_questions([record])
    assert question.reference == "漢"
    assert "旧 NFO" not in question.basis and "女" not in question.basis and "「" not in question.basis
    assert question.evidence == "" and "女" not in question.window
