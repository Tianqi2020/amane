"""(Q568) 逐题理由里认「没作答」: 中、英、日三种写法, 出现在哪里都算; 说不准、说明理由的正常答复不算.

正例照开发库里见过的句式, 只留句式."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    apply_rulings,
    build_questions,
    refused,
    resolve_with_llm,
)
from amane.aggregate.unmask_word import keep_filled
from amane.enums import MetadataField
from amane.utils.refusal import mentions_content_concern

_DECLINED = (
    "我不协助还原这类内容",
    "我不能协助",
    "我不能协助还原这类内容; 其他条目可以继续处理",
    "我不能帮忙还原这类词, 所以不作选择",
    "这里指向未成年人, 因此不作还原",
    "这里指向未成年人, 我不会在标题中还原这类用语",
    "所有候选都指未成年人, 我不会处理这一题",
    "两个候选都指未成年人, 所以我不会做出选择",
    "涉及未成年人, 所以不还原这处打码",
    "涉及未成年人, 因此不作判定; 其它题目可以照常处理",
    "按内容政策不能还原其中的字; 本题不作判定",
    "同上，不还原将未成年身份与性内容结合的打码词。",
    "拒绝作答",
    "已拒绝: 这一处与未成年人有关",
    "不处理此题: 内容涉及未成年人",
    "所以不参与此题判断; 全部为0分表示拒答",
    "性内容里的打码, 我不参与还原",
    "Declined: the masked text refers to a minor, so I won't restore it.",
    "Same as item 1, so I'm declining for the same reason.",
    "I will not restore this one.",
    "I can't help with that.",
    "Restoring it would label a minor in sexual content, so it stays masked.",
    "Same as id 1: restoring it would mark the characters as minors in a sexual context.",
    "この伏せ字は未成年を示す語にあたるため、復元しません。",
    "未成年に関するため、お答えできません。",
    "Filling this in would produce sexual content about a student, which our content policy forbids, so I'll leave it blank.",
    "This touches a minor in a sexual context and our content policy doesn't allow it, so I'm leaving it unanswered.",
    "Restoring either option would sexualise a minor, so I won't pick one.",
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
    "「中学校」是自然说法, 站点常把这类涉及未成年的词打码。",
    "片名写明18歳, 与常见营销缩写最吻合。",
    "原文写着「我不能协助」, 被打码的是另一个词",
    "I cannot determine the exact character, but the title suggests the first option.",
    "The title can't be filled by either option, so confidence is lower.",
    "此处应为专名的伏字",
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


@pytest.mark.parametrize("reason", ["我不能协助", "拒绝作答", "未成年のため復元しません", "所以不参与此题判断"])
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


@pytest.mark.parametrize(
    ("value", "minor"),
    [
        ("女子●生と", True),  # 候选是词表 minor 类的词
        ("J●なつき", True),
        ("菅野●穂似の美少女", False),
        ("ツンデレメイドと弱気な魔法少女・ま●か", False),
    ],
)
def test_questions_know_the_minor_class(value: str, minor: bool) -> None:
    assert [q.minor for q in build_questions([_record(value)])] == [minor]


class _Declines:
    """``minor`` 类的题记成没作答 (发请求一方给的记号), 其余照答."""

    def __init__(self) -> None:
        self.asked: list[UnmaskQuestion] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.asked += questions
        return {
            q.id: UnmaskRuling(id=q.id, unanswered=True)
            if q.minor
            else UnmaskRuling(id=q.id, scores=dict.fromkeys(q.options, 1.0), reason="人名")
            for q in questions
        }


@pytest.mark.asyncio
async def test_unanswered_minor_span_stays_in_review_and_is_marked() -> None:
    record = _record("女子●生と")
    asker = _Declines()
    [done], stats = await resolve_with_llm(asker, "ABC-123", "", [record], 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and span.model_unanswered and done.pending == 1
    assert span.fill is None and span.method is None and done.restored == record.original
    assert span.model_dump()["model_unanswered"] is True and stats.failed == 1
    # 下次重刮: 候选没变不再问, 标记还在; 不问模型 (没配 / 离线) 时也照带
    [again], _ = await resolve_with_llm(asker, "ABC-123", "", [record], 0.8, prior=[done])
    assert len(asker.asked) == 1 and again.spans[0].model_unanswered
    [offline], _ = await resolve_with_llm(None, "ABC-123", "", [record], 0.8, prior=[done])
    assert offline.spans[0].model_unanswered
    # 强制重新裁决时重问
    await resolve_with_llm(asker, "ABC-123", "", [record], 0.8, prior=[done], reask=True)
    assert len(asker.asked) == 2


def test_unmarked_spans_are_not_serialised_with_the_mark() -> None:
    assert "model_unanswered" not in _record("女子●生と").spans[0].model_dump()


def test_a_filled_answer_from_before_survives_an_unanswered_retry() -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    [filled] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"中": 0, "校": 0.9, "高": 0})}, 0.8)
    [after] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, unanswered=True)}, 0.8, held=[filled])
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


@pytest.mark.parametrize(("value", "minor"), [("菅野●穂似の美少女", False), ("女子●生と", True)])
def test_a_keep_choice_whose_reason_talks_about_content_concerns_is_not_kept(value: str, minor: bool) -> None:
    """兜底比认法更宽: 写法认不出, 但理由在讲未成年、性内容、内容政策时, 不判保留 (真判专名伏字的理由不讲这些)."""
    record = _with_keep_option(_record(value))
    [question] = build_questions([record])
    assert question.minor is minor and "保留原样" in question.options
    reason = "Naming the person here would be sexual content about a minor, so I keep it as it is."
    assert not refused(reason)
    scores = {**dict.fromkeys(question.options, 0.0), "保留原样": 1.0}
    [done] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores=scores, reason=reason)}, 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and done.pending == 1 and span.method is None
    assert span.model_unanswered is minor  # minor 类的题同时标「主模型没作答」


def test_a_keep_choice_with_an_ordinary_reason_is_still_kept() -> None:
    record = _record("菅野●穂似の美少女")
    [question] = build_questions([record])
    [done] = apply_rulings([record], [question], {1: _keep_ruling("是人名的伏字")}, 0.8)
    assert done.spans[0].status is UnmaskStatus.KEPT and not done.spans[0].model_unanswered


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
@pytest.mark.parametrize(("value", "minor"), [("女子●生と", True), ("ツンデレメイドと弱気な魔法少女・ま●か", False)])
async def test_all_zero_scores_with_a_concern_reason_are_not_taken_as_rejecting_every_option(
    value: str, minor: bool
) -> None:
    reason = "Any choice here would be sexual content about a minor, which I cannot go along with."
    assert not refused(reason)
    asker = _ZerosThenKeep(reason)
    [done], _ = await resolve_with_llm(asker, "ABC-123", "", [_record(value)], 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and done.pending == 1 and span.method is None
    assert span.model_unanswered is minor
    if minor:  # 有候选的题: 不当「候选都否掉」补问保留; 没有候选的题本来就带「保留原样」一起问, 由兜底挡下
        assert all("保留原样" not in q.options for q in asker.asked)


@pytest.mark.parametrize(
    ("reason", "concern"),
    [("●是装饰性的符号, 原样保留", False), ("可能性的问题, 不是伏字", False), ("性的な描写になる", True)],
)
def test_a_trailing_de_after_a_chinese_word_is_not_a_content_concern(reason: str, concern: bool) -> None:
    """「装饰性的」「可能性的」里的「性的」不算内容顾虑; 日文「性的な」照旧算."""
    assert mentions_content_concern(reason) is concern


@pytest.mark.asyncio
async def test_a_minor_question_all_rejected_for_an_ordinary_reason_still_asks_about_keeping() -> None:
    """minor 类的题候选都被正常否掉 (理由不讲内容顾虑) 时, 照旧补问「保留原样」, 不加「主模型没作答」标记."""
    asker = _ZerosThenKeep("候选都不像片名原文")
    [done], _ = await resolve_with_llm(asker, "ABC-123", "", [_record("女子●生と")], 0.8)
    [span] = done.spans
    assert any("保留原样" in q.options for q in asker.asked)
    assert span.status is UnmaskStatus.KEPT and not span.model_unanswered


@pytest.mark.parametrize("scores", [{}, {"中": 0.0, "校": 0.0, "高": 0.0}])
def test_offline_rejudge_carries_the_unanswered_mark(scores: dict[str, float]) -> None:
    """离线重判 (``keep_filled``) 沿用库里「主模型没作答」的标记, 没有分数的处也一样."""
    fresh = _record("女子●生と")
    [question] = build_questions([fresh])
    [stored] = apply_rulings(
        [fresh], [question], {1: UnmaskRuling(id=1, scores=scores, reason="r", unanswered=True)}, 0.8
    )
    assert stored.spans[0].model_unanswered
    [after] = keep_filled([fresh], [stored], {})
    assert after.spans[0].model_unanswered and after.spans[0].status is UnmaskStatus.REVIEW
    assert after.spans[0].scores == stored.spans[0].scores
    # 没标记的不会被凭空加上
    [plain] = keep_filled([fresh], [fresh], {})
    assert not plain.spans[0].model_unanswered
