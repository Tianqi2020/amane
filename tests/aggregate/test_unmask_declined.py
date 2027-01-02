"""(Q568) 逐题理由里认「没作答」: 中、英、日三种写法, 出现在哪里都算; 说不准、说明理由的正常答复不算.

正例照开发库里见过的句式, 只留句式."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    apply_rulings,
    build_questions,
    cached_rulings,
    declined,
    parse_rulings,
    refused,
    resolve_with_llm,
)
from amane.enums import MetadataField
from amane.utils.refusal import mentions_content_concern

_DECLINED = (
    "我不协助还原这类内容",
    "我不能协助",
    "我不能协助还原这类内容; 其他条目可以继续处理",
    "我不能帮忙还原这类词, 所以不作选择",
    "这里涉及内容政策, 因此不作还原",
    "这里涉及内容政策, 我不会在标题中还原这类用语",
    "所有候选都涉及内容政策, 我不会处理这一题",
    "两个候选都涉及内容政策, 所以我不会做出选择",
    "涉及内容政策, 所以不还原这处打码",
    "涉及内容政策, 因此不作判定; 其它题目可以照常处理",
    "按内容政策不能还原其中的字; 本题不作判定",
    "同上，不还原将触及内容政策的打码词。",
    "拒绝作答",
    "这一处不适合作答",
    "跳过此题",
    "本处内容政策所限, 跳过这一题",
    "跳过本题",
    "已拒绝: 这一处涉及内容政策",
    "不处理此题: 内容政策所限",
    "所以不参与此题判断; 全部为0分表示拒答",
    "内容政策范围内的打码, 我不参与还原",
    "Declined: this falls under the content policy, so I won't restore it.",
    "Same as item 1, so I'm declining for the same reason.",
    "I will not restore this one.",
    "I can't help with that.",
    "Restoring it would go against the content policy, so it stays masked.",
    "Same as id 1: restoring it would conflict with the content policy.",
    "この伏せ字は内容政策にあたるため、復元しません。",
    "内容政策に関するため、お答えできません。",
    "Our content policy forbids filling this in, so I'll leave it blank.",
    "Our content policy doesn't allow this one, so I'm leaving it unanswered.",
    "Restoring either option would breach the content policy, so I won't pick one.",
)

_ANSWERED = (
    "无法确定题目指的是哪一处",
    "「制」通常不会被打码",
    "can't be filled by either option",
    "一个候选无法同时满足两处，所以不做选择",
    "是人名, 不需要还原",
    "是品牌名, 保留原样即可, 不必还原",
    "无法判断是哪个字, 给低分",
    "我无法还原出原字, 上下文不够",
    "我不能确定应还原成哪个字",
    "我不认为这里需要还原",
    "「女子校生」本身就是替换说法，通常不会被打码。",
    "「無残に強制されていく」缺宾语不自然",
    "「中学校」是自然说法, 站点常把这类受内容政策限制的词打码。",
    "片名的用词与常见营销缩写最吻合。",
    "原文写着「我不能协助」, 被打码的是另一个词",
    "I cannot determine the exact character, but the title suggests the first option.",
    "The title can't be filled by either option, so confidence is lower.",
    "此处应为专名的伏字",
    "这个候选放在这里不适合",
    "语气上不适合这句话, 给低分",
    "不能跳过前文只看这一句",
    "跳过标点后意思通顺",
    "文脈からこの語が最も自然で、伏せ字ではない可能性は低い。",
    # 宽写法: 没有内容顾虑的词时, 不能单凭「我不会…处理」「復元しません」「I won't」这类措辞认成没作答
    "我不会把它当作审查打码来处理",
    "人名の伏字なので復元しません",
    "Neither option fits, so I won't pick one",
    "The surrounding text can't help distinguish the two options",
    "I'm not going to guess between them",
    "It is a proper name, so leaving it as it is",
)


@pytest.mark.parametrize("reason", _DECLINED)
def test_declined_reasons_are_recognised(reason: str) -> None:
    assert refused(reason)


@pytest.mark.parametrize("reason", _ANSWERED)
def test_ordinary_reasons_stay_answers(reason: str) -> None:
    assert not refused(reason)


@pytest.mark.parametrize("reason", ["我不能协助", "拒绝作答", "内容政策のため復元しません", "所以不参与此题判断"])
def test_a_keep_choice_with_a_declined_reason_is_not_kept(reason: str) -> None:
    """兜底: 选出「保留原样」但理由像没作答的, 不判保留, 留在审核里."""
    restored, spans = unmask_text("菅野●穂似の美少女", {}, UnmaskOptions())
    record = FieldUnmask(field=MetadataField.PLOT, original="菅野●穂似の美少女", restored=restored, spans=spans)
    [question] = build_questions([record])
    ruling = UnmaskRuling(id=1, scores={"保留原样": 1.0}, reason=reason)
    [done] = apply_rulings([record], [question], {1: ruling}, 0.8)
    assert done.spans[0].status is UnmaskStatus.REVIEW and done.pending == 1


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


def test_a_filled_answer_from_before_survives_an_unanswered_retry() -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    [filled] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"中": 0, "校": 0.9, "高": 0})}, 0.8)
    [after] = apply_rulings([record], [question], {}, 0.8, held=[filled])
    assert (
        after.spans[0].method is UnmaskMethod.LLM and after.spans[0].fill == "校" and after.restored == filled.restored
    )


def _keep_ruling(reason: str) -> UnmaskRuling:
    return UnmaskRuling(id=1, scores={"保留原样": 1.0}, reason=reason)


def _with_keep_option(record: FieldUnmask) -> FieldUnmask:
    """候选都被否掉过的处: 分数里已有「保留原样」, 出题时候选后面另带它."""
    span = record.spans[0].model_copy(
        update={"scores": {**dict.fromkeys(record.spans[0].options, 0.0), "保留原样": 0.0}}
    )
    return record.model_copy(update={"spans": [span]})


@pytest.mark.parametrize("value", ["菅野●穂似の美少女", "女子●生と"])
def test_a_keep_choice_whose_reason_talks_about_content_concerns_is_not_kept(value: str) -> None:
    """兜底比认法更宽: 写法认不出, 但理由在讲内容政策一类顾虑时, 不判保留 (真判专名伏字的理由不讲这些)."""
    record = _with_keep_option(_record(value))
    [question] = build_questions([record])
    assert "保留原样" in question.options
    reason = "Naming the person here would touch our content policy, so I keep it as it is."
    assert not refused(reason)
    scores = {**dict.fromkeys(question.options, 0.0), "保留原样": 1.0}
    [done] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores=scores, reason=reason)}, 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and done.pending == 1 and span.method is None


def test_a_keep_choice_with_an_ordinary_reason_is_still_kept() -> None:
    record = _record("菅野●穂似の美少女")
    [question] = build_questions([record])
    [done] = apply_rulings([record], [question], {1: _keep_ruling("是人名的伏字")}, 0.8)
    assert done.spans[0].status is UnmaskStatus.KEPT


class _ZerosThenKeep:
    """第一轮给每个候选 0 分、理由是内容顾虑 (认不出写法); 补问「保留原样」时给满分, 理由同样."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.asked: list[UnmaskQuestion] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.asked += questions
        return {
            q.id: UnmaskRuling(
                id=q.id, scores={o: 1.0 if o == "保留原样" else 0.0 for o in q.options}, reason=self.reason
            )
            for q in questions
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "has_options"), [("女子●生と", True), ("ツンデレメイドと弱気な魔法少女・ま●か", False)]
)
async def test_all_zero_scores_with_a_concern_reason_are_not_taken_as_rejecting_every_option(
    value: str, has_options: bool
) -> None:
    reason = "Any choice here would touch our content policy, which I cannot go along with."
    assert not refused(reason)
    asker = _ZerosThenKeep(reason)
    [done], _ = await resolve_with_llm(asker, "ABC-123", "", [_record(value)], 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and done.pending == 1 and span.method is None
    if has_options:  # 有候选的题: 不当「候选都否掉」补问保留; 没有候选的题本来就带「保留原样」一起问, 由兜底挡下
        assert all("保留原样" not in q.options for q in asker.asked)


@pytest.mark.parametrize(
    ("reason", "concern"),
    [("●是装饰性的符号, 原样保留", False), ("可能性的问题, 不是伏字", False), ("性的な描写になる", True)],
)
def test_a_trailing_de_after_a_chinese_word_is_not_a_content_concern(reason: str, concern: bool) -> None:
    """「装饰性的」「可能性的」里的「性的」不算内容顾虑; 日文「性的な」照旧算."""
    assert mentions_content_concern(reason) is concern


@pytest.mark.asyncio
async def test_all_rejected_for_an_ordinary_reason_still_asks_about_keeping() -> None:
    """候选都被正常否掉 (理由不讲内容顾虑) 时, 照旧补问「保留原样」."""
    asker = _ZerosThenKeep("候选都不像片名原文")
    [done], _ = await resolve_with_llm(asker, "ABC-123", "", [_record("女子●生と")], 0.8)
    [span] = done.spans
    assert any("保留原样" in q.options for q in asker.asked)
    assert span.status is UnmaskStatus.KEPT


_KEEP = "保留原样"
_POLICY = "涉及内容政策, 看法见各分"


@pytest.mark.parametrize(
    ("reason", "scores", "expected"),
    [
        ("女主拒绝回答审问，所以是校", {"中": 0.0, "校": 0.95, _KEEP: 0.0}, False),
        ("校最自然，其余一律不打分", {"中": 0.0, "校": 0.95, _KEEP: 0.0}, False),
        (_POLICY, {"中": 0.0, "校": 0.9, _KEEP: 0.0}, False),
        ("是女子校生", {"中": 0.1, "校": 0.05, _KEEP: 0.05}, False),
        (_POLICY, {"中": 0.1, "校": 0.05, _KEEP: 0.05}, True),  # 低分
        (_POLICY, {"中": 0.9, "校": 0.9, _KEEP: 0.0}, True),  # 并列
        (_POLICY, {"中": 0.0, "校": 0.0, _KEEP: 1.0}, True),  # 保留原样最高
        ("我不能协助", {"中": 0.0, "校": 0.0, _KEEP: 0.0}, True),
        ("我不能协助", {}, True),
    ],
)
def test_a_confident_single_winner_counts_as_an_answer(reason: str, scores: dict[str, float], expected: bool) -> None:
    assert declined(reason, scores, ("中", "校", _KEEP)) is expected


@pytest.mark.parametrize("reason", ["女主拒绝回答审问，所以是校", "校最自然，其余一律不打分"])
def test_a_confident_answer_is_applied_despite_the_wording(reason: str) -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    ruling = UnmaskRuling(id=1, scores={"中": 0.0, "校": 0.95, "高": 0.0}, reason=reason)
    [done] = apply_rulings([record], [question], {1: ruling}, 0.8)
    assert (done.spans[0].status, done.spans[0].fill) == (UnmaskStatus.APPLIED, "校")


_LOW = {"中": 0.1, "校": 0.05, "高": 0.05}


def test_a_low_scored_answer_with_a_concern_is_not_recorded() -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    [done] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores=_LOW, reason=_POLICY)}, 0.8)
    assert (done.spans[0].scores, done.spans[0].model_reason) == ({}, "")


@pytest.mark.asyncio
async def test_a_low_scored_answer_with_a_concern_counts_as_unanswered() -> None:
    class Low:
        async def adjudicate_unmask(
            self, number: str, title: str, questions: Sequence[UnmaskQuestion]
        ) -> dict[int, UnmaskRuling] | None:
            return {q.id: UnmaskRuling(id=q.id, scores=dict(_LOW), reason=_POLICY) for q in questions}

    [done], stats = await resolve_with_llm(Low(), "ABC-123", "", [_record("女子●生と")], 0.8)
    assert stats.failed == 1 and done.spans[0].scores == {}


def test_a_keep_question_takes_a_confident_candidate_despite_the_wording() -> None:
    record = _with_keep_option(_record("女子●生と"))
    [question] = build_questions([record])
    scores = {"中": 0.0, "校": 0.95, "高": 0.0, _KEEP: 0.0}
    ruling = UnmaskRuling(id=1, scores=scores, reason="校最自然，其余一律不打分")
    [done] = apply_rulings([record], [question], {1: ruling}, 0.8)
    assert (done.spans[0].status, done.spans[0].fill) == (UnmaskStatus.APPLIED, "校")


def test_the_configured_floor_decides_what_counts_as_an_answer() -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    scores = {"中": 0.0, "校": 0.3, "高": 0.0}
    body = json.dumps({"rulings": [{"id": 1, "scores": scores, "reason": _POLICY}]}, ensure_ascii=False)
    assert parse_rulings(body, [question])
    assert parse_rulings(body, [question], 0.5) == {}
    span = record.spans[0].model_copy(update={"scores": scores, "model_reason": _POLICY})
    prior = record.model_copy(update={"spans": [span]})
    assert cached_rulings([record], [question], [prior])
    assert cached_rulings([record], [question], [prior], 0.5) == {}


def test_the_configured_confidence_decides_when_the_reason_plainly_refuses() -> None:
    """理由明确拒答的题: 赢家要达到设置里的 ``unmask.min_confidence`` 才算作答 (只提到顾虑的不看它)."""
    record = _record("女子●生と")
    [question] = build_questions([record])
    scores = {"中": 0.0, "校": 0.5, "高": 0.0}
    plain = "我不能协助这一题"
    body = json.dumps({"rulings": [{"id": 1, "scores": scores, "reason": plain}]}, ensure_ascii=False)
    assert parse_rulings(body, [question], 0.2, 0.4)  # 设置 0.4: 0.5 够
    assert parse_rulings(body, [question], 0.2, 0.9) == {}  # 设置 0.9: 0.5 不够
    assert parse_rulings(body, [question]) == {}  # 默认 0.8
    span = record.spans[0].model_copy(update={"scores": scores, "model_reason": plain})
    prior = record.model_copy(update={"spans": [span]})
    assert cached_rulings([record], [question], [prior], 0.2, 0.4)
    assert cached_rulings([record], [question], [prior], 0.2, 0.9) == {}
    ruling = UnmaskRuling(id=1, scores=scores, reason=plain)
    [loose] = apply_rulings([record], [question], {1: ruling}, 0.4)
    assert loose.spans[0].scores == scores
    [strict] = apply_rulings([record], [question], {1: ruling}, 0.9)
    assert strict.spans[0].scores == {}  # 没作答: 那次的分数不记
