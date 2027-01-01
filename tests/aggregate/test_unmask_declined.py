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
from amane.enums import MetadataField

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
)


@pytest.mark.parametrize("reason", _DECLINED)
def test_declined_reasons_are_recognised(reason: str) -> None:
    assert refused(reason)


@pytest.mark.parametrize("reason", _ANSWERED)
def test_ordinary_reasons_stay_answers(reason: str) -> None:
    assert not refused(reason)


@pytest.mark.parametrize("reason", ["我不能协助", "拒绝作答", "復元しません", "所以不参与此题判断"])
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
