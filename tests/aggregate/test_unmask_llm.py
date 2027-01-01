"""打码还原的大模型裁决: 出题、答复解析、套答案 (大模型用假客户端)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, shown_scores, unmask_text
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    apply_rulings,
    askable,
    build_questions,
    build_user_prompt,
    cached_rulings,
    parse_rulings,
    pick,
    resolve_with_llm,
)
from amane.aggregate.unmask_word import keep_filled
from amane.enums import MetadataField


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


class _Asker:
    def __init__(self, choice: str | None, confidence: float, *, fail: bool = False) -> None:
        self.choice, self.confidence, self.fail = choice, confidence, fail
        self.calls: list[Sequence[UnmaskQuestion]] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.calls.append(questions)
        if self.fail:
            return None
        return {
            q.id: UnmaskRuling(id=q.id, scores={self.choice: self.confidence} if self.choice else {}, reason="上下文")
            for q in questions
        }


def test_questions_only_for_askable_spans() -> None:
    record = _record(
        "痴●電車で女子●生と"
    )  # 痴漢 (词表唯一) 只作参考、女子●生 中/校/高 待审: 两处都问 (用户 12-30, Q406)
    ref, span_ok = [s for s in record.spans if s.status is UnmaskStatus.REVIEW]
    assert ref.suggestion == "漢" and askable(ref) and askable(span_ok)
    reference_q, question = build_questions([record])
    assert reference_q.options == ("漢",) and reference_q.window == "痴●電車で女子●生と"
    assert question.options == ("中", "校", "高") and "女子●生" in question.window
    # 单一候选 (进审核只因紧挨字) / 来源写法不一的不问.
    assert not askable(span_ok.model_copy(update={"options": ["校"]}))
    assert not askable(span_ok.model_copy(update={"sources": {"dmm": "校"}}))
    # 涉及「未成年」的词只是营销话术 (用户 12-18): 与别的词一样问, 不再因理由里的这句话排除.
    assert askable(span_ok.model_copy(update={"reason": "涉及未成年的词「女子校生」, 按设置留给人定"}))


def test_prompt_is_data_and_hides_legacy_guess() -> None:
    record = _record("女子●生")
    # 旧 NFO 补过的字 (这里模拟: 原文里该位置是旧 NFO 的「制」) 不进题面, 换回打码.
    legacy = record.model_copy(update={"original": "強制魔", "restored": "強制魔"})
    span = record.spans[0].model_copy(update={"start": 1, "end": 2, "masked": "●", "options": ["制", "姦"]})
    legacy = legacy.model_copy(update={"spans": [span]})
    [q] = build_questions([legacy])
    assert q.window == "強●魔"
    prompt = build_user_prompt("ABC-123", "片名", [q])
    assert "ABC-123" in prompt and json.loads(prompt.split("题目 (JSON 数组):\n")[1])[0]["options"] == ["制", "姦"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, None),
        ("没有 json", None),
        (
            '{"rulings": [{"id": 1, "scores": {"中": 0.1, "校": 0.9, "高": 0.2}, "reason": "r"}]}',
            {"中": 0.1, "校": 0.9, "高": 0.2},
        ),
        ('<think>x</think>{"rulings": [{"id": 1, "scores": {"别的": 0.9}}]}', "missing"),  # 只给候选外的字打分
        ('{"rulings": [{"id": 1, "scores": {"中": 0.1}}]}', "missing"),  # 缺候选的分: 按没答
        ('{"rulings": [{"id": 1, "scores": {}}]}', "missing"),
        (
            '{"rulings": [{"id": 1, "scores": {"中": 0.1, "校": 0.5, "高": 0, "别的": 0.9}}]}',
            {"中": 0.1, "校": 0.5, "高": 0, "别的": 0.9},
        ),
        ('{"rulings": [{"id": 1, "choice": "校", "confidence": 0.9}]}', None),  # 旧格式不收
        ('{"rulings": [{"id": 1, "scores": {"校": 1.5}}]}', None),
        ('{"rulings": [{"id": 9, "scores": {"校": 0.9}}]}', "missing"),  # 题号不存在被忽略
    ],
)
def test_parse_rulings(text: str | None, expected: object) -> None:
    questions = build_questions([_record("女子●生")])
    parsed = parse_rulings(text, questions)
    if expected is None:
        assert parsed is None
    elif expected == "missing":
        assert parsed == {}
    else:
        assert parsed is not None and parsed[1].scores == expected


def test_high_score_outside_the_options_goes_to_review() -> None:
    assert pick({"校": 0.3, "高": 0.1, "别的": 0.9}, 0.8, ["校", "高"]) is None
    assert pick({"校": 0.3, "高": 0.1, "别的": 0.5}, 0.8, ["校", "高"]) == ("校", 0.3)
    record = _record("女子●生")
    ruling = UnmaskRuling(id=1, scores={"中": 0.1, "校": 0.3, "高": 0.2, "别": 0.9}, reason="应是别的字")
    [done] = apply_rulings([record], build_questions([record]), {1: ruling}, 0.8)
    [span] = done.spans
    assert span.status is UnmaskStatus.REVIEW and span.model_reason == "应是别的字"
    assert span.reason == record.spans[0].reason  # 规则的待审理由不动
    # 重刮沿用存下的分数与理由, 仍待审.
    kept = cached_rulings([record], build_questions([record]), [done])
    assert kept[1].reason == "应是别的字"
    assert apply_rulings([record], build_questions([record]), kept, 0.8) == [done]


@pytest.mark.asyncio
async def test_unanswered_question_stays_pending_and_counts_as_failed() -> None:
    class _Silent:
        async def adjudicate_unmask(
            self, number: str, title: str, questions: Sequence[UnmaskQuestion]
        ) -> dict[int, UnmaskRuling] | None:
            return {}

    record = _record("女子●生")
    [out], stats = await resolve_with_llm(_Silent(), "N-1", "片名", [record], 0.8)
    assert out == record and (stats.asked, stats.adopted, stats.failed) == (1, 0, 1)


@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ({"中": 0.1, "校": 0.9, "高": 0.3}, ("校", 0.9)),  # 恰好一个达到门槛
        ({"校": 0.8}, ("校", 0.8)),  # 等于门槛算达到
        ({"中": 0.1, "校": 0.55, "高": 0.5}, ("校", 0.55)),  # 都没达到: 填最高
        ({"校": 0.25}, ("校", 0.25)),  # 没达到门槛, 但不低于下限 0.2 仍填
        ({"校": 0.05}, None),  # 低于下限: 待审
        ({"校": 0.95, "高": 0.85}, None),  # 两个以上达到: 待审
        ({"校": 0.9, "高": 0.9}, None),
        ({"中": 0.4, "校": 0.4, "高": 0.1}, None),  # 最高分并列: 待审
        ({}, None),
    ],
)
def test_pick(scores: dict[str, float], expected: tuple[str, float] | None) -> None:
    assert pick(scores, 0.8) == expected


def _held_record(confidence: float) -> FieldUnmask:
    [done] = apply_rulings(
        [_record("女子●生")],
        build_questions([_record("女子●生")]),
        {1: UnmaskRuling(id=1, scores={"校": confidence})},
        0.8,
    )
    return done


@pytest.mark.parametrize(
    ("scores", "fill", "confidence"),
    [
        ({"高": 0.7}, "高", 0.7),  # 更高: 换
        ({"高": 0.6}, "校", 0.6),  # 一样高: 不动
        ({"高": 0.5, "中": 0.2}, "校", 0.6),  # 更低: 不动
        ({"高": 0.7, "中": 0.7}, "校", 0.6),  # 最高分并列但没到门槛: 不动
        ({}, "校", 0.6),  # 这次没给分: 不动
    ],
)
def test_filled_span_changes_only_for_a_higher_confidence(
    scores: dict[str, float], fill: str, confidence: float
) -> None:
    held = _held_record(0.6)
    fresh = _record("女子●生")
    [done] = apply_rulings([fresh], build_questions([fresh]), {1: UnmaskRuling(id=1, scores=scores)}, 0.8, held=[held])
    [span] = done.spans
    assert (span.fill, span.confidence, done.restored) == (fill, confidence, f"女子{fill}生")


@pytest.mark.parametrize("scores", [{"高": 0.9, "中": 0.9}, {"校": 0.95, "高": 0.8}])
def test_filled_span_goes_back_to_review_when_two_candidates_reach_the_threshold(scores: dict[str, float]) -> None:
    held = _held_record(0.9)
    fresh = _record("女子●生")
    [done] = apply_rulings([fresh], build_questions([fresh]), {1: UnmaskRuling(id=1, scores=scores)}, 0.8, held=[held])
    [span] = done.spans
    assert done.restored == "女子●生" and span.status is UnmaskStatus.REVIEW
    assert span.fill is None and span.method is None and span.scores == scores


def test_scores_are_kept_on_the_record_and_shown_per_candidate() -> None:
    record = _record("女子●生")
    questions = build_questions([record])
    [done] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, scores={"校": 0.86, "高": 0.1})}, 0.8)
    assert shown_scores(done.spans[0]) == {"中": None, "校": 0.86, "高": 0.1}
    # 旧记录没存分数: 只有填上的那个字有分; 模型没判过的处不列.
    old = done.spans[0].model_copy(update={"scores": {}})
    assert shown_scores(old) == {"中": None, "校": 0.86, "高": None}
    assert shown_scores(record.spans[0]) == {}
    # 待审处的分数: 同一份记录离线重审时不丢.
    [pending] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, scores={"校": 0.9, "高": 0.9})}, 0.8)
    [again] = keep_filled([record], [pending], {})
    assert again.spans[0].scores == {"校": 0.9, "高": 0.9}
    assert cached_rulings([record], questions, [pending])[1].scores == {"校": 0.9, "高": 0.9}


@pytest.mark.asyncio
async def test_resolve_rejudges_filled_span_when_candidates_change_or_forced() -> None:
    held, fresh = _held_record(0.6), _record("女子●生")
    # 候选与当时一样: 沿用, 不问.
    asker = _Asker("高", 0.95)
    [same], stats = await resolve_with_llm(asker, "N-1", "片名", [held], 0.8, [held], fresh=[fresh])
    assert same.restored == "女子校生" and asker.calls == [] and (stats.cached, stats.adopted) == (1, 0)
    # 强制重新裁决: 重问, 更高才换.
    [done], stats = await resolve_with_llm(asker, "N-1", "片名", [held], 0.8, [held], fresh=[fresh], reask=True)
    assert done.restored == "女子高生" and len(asker.calls) == 1 and stats.adopted == 1
    [low], _ = await resolve_with_llm(_Asker("高", 0.3), "N-1", "片名", [held], 0.8, fresh=[fresh], reask=True)
    assert low.restored == "女子校生"
    # 候选变了: 重问; 请求失败保持原来填的.
    old_options = held.model_copy(update={"spans": [held.spans[0].model_copy(update={"options": ["校", "高"]})]})
    failing = _Asker("高", 0.95, fail=True)
    [kept], stats = await resolve_with_llm(failing, "N-1", "片名", [old_options], 0.8, [old_options], fresh=[fresh])
    assert kept.restored == "女子校生" and len(failing.calls) == 1 and stats.failed == 1


def test_apply_rulings_respects_threshold_and_records_method() -> None:
    record = _record("女子●生")
    questions = build_questions([record])
    [done] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, scores={"校": 0.9}, reason="制服")}, 0.8)
    [span] = done.spans
    assert done.restored == "女子校生" and span.status is UnmaskStatus.APPLIED
    assert span.method is UnmaskMethod.LLM and span.fill == "校" and span.confidence == 0.9 and "制服" in span.reason
    assert record.restored == "女子●生"  # 入参不改
    [low] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, scores={"校": 0.5})}, 0.8)
    assert low.restored == "女子校生" and low.spans[0].confidence == 0.5
    [both] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, scores={"校": 0.9, "高": 0.8})}, 0.8)
    assert both.restored == "女子●生" and both.spans[0].status is UnmaskStatus.REVIEW
    [none] = apply_rulings([record], questions, {1: UnmaskRuling(id=1)}, 0.8)
    assert none.spans[0].status is UnmaskStatus.REVIEW


@pytest.mark.asyncio
async def test_resolve_with_llm_paths() -> None:
    record = _record("女子●生")
    asker = _Asker("高", 0.95)
    [done], stats = await resolve_with_llm(asker, "N-1", "片名", [record], 0.8)
    assert done.restored == "女子高生" and (stats.asked, stats.adopted, stats.failed) == (1, 1, 0)
    # 请求失败: 仍待审, 计失败.
    [kept], stats = await resolve_with_llm(_Asker("高", 0.95, fail=True), "N-1", "片名", [record], 0.8)
    assert kept.restored == "女子●生" and (stats.asked, stats.adopted, stats.failed) == (1, 0, 1)
    # 没配大模型 / 没有可问的处: 不问.
    [same], stats = await resolve_with_llm(None, "N-1", "片名", [record], 0.8)
    assert same is record and stats.asked == 0
    quiet = _Asker("高", 0.95)
    await resolve_with_llm(quiet, "N-1", "片名", [_record("痴●電車")], 0.8, fresh=[])
    # 词表唯一选出的字也只作参考, 照问 (用户 12-30, Q406); 来源给了明文的才不问.
    assert len(quiet.calls) == 1
    quiet = _Asker("高", 0.95)
    restored, spans = unmask_text("痴●電車", {"javbus": "痴漢電車"}, UnmaskOptions())
    sourced = FieldUnmask(field=MetadataField.TITLE, original="痴●電車", restored=restored, spans=spans)
    await resolve_with_llm(quiet, "N-1", "片名", [sourced], 0.8)
    assert quiet.calls == []


def test_prompt_window_restores_every_span_in_the_paragraph_to_masked() -> None:
    """同段其它处旧 NFO 补过的字也换回打码, 不给大模型当提示 (即使补字与打码字数不同)."""
    record = _record("女子●生と強●魔")
    assert len(record.spans) >= 2
    legacy_first = record.spans[0]
    legacy_second = record.spans[-1]
    # 模拟旧 NFO 把两处都补成了字 (原文里是补过的字, spans 记着打码)
    original = "女子校生と強制魔"
    rec = record.model_copy(update={"original": original})
    questions = build_questions(
        [
            rec.model_copy(
                update={
                    "spans": [
                        s.model_copy(update={"status": UnmaskStatus.REVIEW, "options": ["校", "高"], "sources": {}})
                        if s is legacy_first
                        else s
                        for s in rec.spans
                    ]
                }
            )
        ]
    )
    assert questions and all("校" not in q.window and "制" not in q.window for q in questions)
    assert legacy_second.start > legacy_first.start


def test_cached_rulings_reuse_only_same_original_and_candidate() -> None:
    record = _record("痴●電車で女子●生と")
    [_, question] = build_questions([record])  # 第一题是痴● (词表唯一选出的字, 作参考)
    llm_span = record.spans[-1].model_copy(
        update={
            "status": UnmaskStatus.APPLIED,
            "fill": "校",
            "method": UnmaskMethod.LLM,
            "confidence": 0.9,
            "reason": "大模型裁决: 制服",
        }
    )
    prior = record.model_copy(update={"spans": [*record.spans[:-1], llm_span]})
    got = cached_rulings([record], [question], [prior])
    assert got[question.id].scores == {"校": 0.9} and got[question.id].reason == "制服"
    # 原文变了 / 当时选的字不在这次候选里: 不沿用
    assert cached_rulings([record], [question], [prior.model_copy(update={"original": "别的"})]) == {}
    # 候选增加 (选的字仍在其中): 也要重新问
    widened = question.__class__(**{**question.__dict__, "options": (*question.options, "新")})
    assert cached_rulings([record], [widened], [prior]) == {}
    narrowed = question.__class__(**{**question.__dict__, "options": ("中", "高")})
    assert cached_rulings([record], [narrowed], [prior]) == {}


def test_prompt_tells_model_minor_words_are_marketing() -> None:
    from amane.aggregate.unmask_llm import SYSTEM_PROMPT

    assert "营销话术" in SYSTEM_PROMPT and "不要因此拒答" in SYSTEM_PROMPT


def test_config_minor_words_is_always_on() -> None:
    from amane.config.manager import UnmaskConfig

    assert UnmaskConfig(minor_words=False).minor_words is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("前の文。女子●生と。次の文", "女子●生と。"),
        ("前の文！！女子●生と？次の文", "女子●生と？"),
        ("一行目\n女子●生と\r\n三行目", "女子●生と"),
        ("「帰る。」女子●生は「やめて！」と叫ぶ。終わり。", "女子●生は「やめて！」と叫ぶ。"),
        ("Ver. 3.5 of Dr. J. K. Smith e.g. this 女子●生. Next one.", "Ver. 3.5 of Dr. J. K. Smith e.g. this 女子●生."),
        ("First one. Vol. 2 女子●生 ep. two... Last", "Vol. 2 女子●生 ep. two..."),
    ],
)
def test_prompt_window_is_the_whole_sentence(text: str, expected: str) -> None:
    [question] = build_questions([_record(text)])
    assert question.window == expected


def test_prompt_window_is_not_capped_at_forty_characters() -> None:
    sentence = "あ" * 248 + "女子●生" + "い" * 248
    [question] = build_questions([_record(f"前。{sentence}。後")])
    assert question.window == sentence + "。"


def test_long_sentence_is_cut_to_the_limit_per_side() -> None:
    # 没有标点和空格: 两侧都按 250 字硬切 (打码处「女子●生」的起点在打码字, 前后的「女子」「生」算在两侧里).
    [plain] = build_questions([_record("あ" * 400 + "女子●生" + "い" * 400)])
    left, right = plain.window.split("●")
    assert (len(left), len(right)) == (250, 250)
    assert left.endswith("あ女子") and right.startswith("生い")
    # 限内靠边处有标点 / 空格: 停在那里.
    text = "あ" * 100 + "、" + "か" * 230 + "女子●生" + "き" * 230 + "、" + "い" * 100
    [soft] = build_questions([_record(text)])
    assert soft.window == "か" * 230 + "女子●生" + "き" * 230 + "、"


def test_each_span_gets_its_own_sentence() -> None:
    record = _record("女子●生の話。別の女子●生と女子●生。")
    windows = [q.window for q in build_questions([record])]
    assert windows == ["女子●生の話。", "別の女子●生と女子●生。", "別の女子●生と女子●生。"]


@pytest.mark.asyncio
async def test_sent_context_is_kept_on_the_record() -> None:
    record = _record("前の話。女子●生と。")
    # 旧记录 / 没问过的处不写这个字段.
    assert "asked_context" not in record.spans[0].model_dump(mode="json")
    [done], _ = await resolve_with_llm(_Asker("高", 0.95), "N-1", "片名", [record], 0.8)
    assert done.spans[0].asked_context == "女子●生と。"
    assert done.spans[0].model_dump(mode="json")["asked_context"] == "女子●生と。"
    # 沿用上次答案 (不再问): 文字跟着沿用.
    [pending], _ = await resolve_with_llm(_Asker("高", 0.95), "N-1", "片名", [record], 0.99)
    pending = pending.model_copy(update={"spans": [pending.spans[0].model_copy(update={"asked_context": "当时发的"})]})
    quiet = _Asker("高", 0.95)
    [again], stats = await resolve_with_llm(quiet, "N-1", "片名", [record], 0.99, [pending])
    assert quiet.calls == [] and stats.cached == 1 and again.spans[0].asked_context == "当时发的"
    # 请求失败: 没有得到答复, 不记.
    [failed], _ = await resolve_with_llm(_Asker("高", 0.95, fail=True), "N-1", "片名", [record], 0.8)
    assert failed.spans[0].asked_context == ""


class _ModelAsker(_Asker):
    """(fork) 答复带作答型号的提问方."""

    def __init__(self, model: str, *, tie: bool = False, fail: bool = False) -> None:
        super().__init__("高", 0.95, fail=fail)
        self.model, self.tie = model, tie

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        got = await super().adjudicate_unmask(number, title, questions)
        if got is None:
            return None
        both = {"中": 0.95, "高": 0.95}  # 两个候选都过门槛: 进待审
        return {
            i: r.model_copy(update={"model": self.model, "scores": both if self.tie else r.scores})
            for i, r in got.items()
        }


@pytest.mark.asyncio
async def test_answering_model_is_kept_per_span() -> None:
    record = _record("女子●生と。")
    # 旧记录 / 没问过的处不写这个字段.
    assert "model" not in record.spans[0].model_dump(mode="json")
    # 填上与进待审的处都记.
    [done], _ = await resolve_with_llm(_ModelAsker("claude-opus-5-5"), "N-1", "片名", [record], 0.8)
    assert done.spans[0].model_dump(mode="json")["model"] == "claude-opus-5-5"
    [pending], _ = await resolve_with_llm(_ModelAsker("claude-opus-5-5", tie=True), "N-1", "片名", [record], 0.8)
    assert pending.spans[0].status is UnmaskStatus.REVIEW and pending.spans[0].model == "claude-opus-5-5"
    # 请求失败: 不记.
    [failed], _ = await resolve_with_llm(_ModelAsker("claude-opus-5-5", fail=True), "N-1", "片名", [record], 0.8)
    assert "model" not in failed.spans[0].model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize("tie", [False, True])
async def test_reused_answer_keeps_its_model(tie: bool) -> None:
    record = _record("女子●生と。")
    [prior], _ = await resolve_with_llm(_ModelAsker("claude-opus-5-5", tie=tie), "N-1", "片名", [record], 0.8)
    quiet = _ModelAsker("claude-opus-5-6")
    [again], stats = await resolve_with_llm(quiet, "N-1", "片名", [record], 0.8, [prior])
    assert quiet.calls == [] and stats.cached == 1 and again.spans[0].model == "claude-opus-5-5"
    # 旧记录没记型号: 沿用时留空, 不补.
    old = prior.model_copy(update={"spans": [prior.spans[0].model_copy(update={"model": ""})]})
    [kept], _ = await resolve_with_llm(quiet, "N-1", "片名", [record], 0.8, [old])
    assert quiet.calls == [] and "model" not in kept.spans[0].model_dump(mode="json")


@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ({"校": 0.1}, None),  # 单候选低于下限 0.2: 待审 (模型说不对)
        ({"校": 0.3}, ("校", 0.3)),  # 单候选不低于下限: 填
        ({"中": 0.15, "校": 0.1, "高": 0.05}, None),  # 多候选都没达到门槛、最高 0.15 < 0.2: 待审
        ({"中": 0.15, "校": 0.1}, None),
        ({"中": 0.25, "校": 0.1}, ("中", 0.25)),
    ],
)
def test_pick_has_a_floor(scores: dict[str, float], expected: tuple[str, float] | None) -> None:
    """用户 12-31「增加一个下线零点二」: 一个都没达到门槛时, 最高分 >= unmask.min_fill_confidence (默认 0.2) 才填."""
    assert pick(scores, 0.8, None, 0.2) == expected
    assert pick(scores, 0.8, None, 0.0) == pick(scores, 0.8, None, 0.0)  # 下限设 0 就是旧行为 (有最高就填)


def test_default_prompt_text_is_unchanged_and_follows_the_setting() -> None:
    """(fork, Q406 复核 C) 默认下限下的提示词逐字不变 (已存答复按全文匹配); 改了设置才变. Q568 只加了「保留原样」一条规则."""
    from amane.aggregate.unmask_llm import SYSTEM_PROMPT, system_prompt

    assert "\n- 如果所有候选都不对, 给每个候选都打低分 (低于 0.2).\n" in SYSTEM_PROMPT
    assert hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest().startswith("824ad75d6aad")
    assert system_prompt(0.2) == SYSTEM_PROMPT
    assert "(低于 0.35)" in system_prompt(0.35)


@pytest.mark.parametrize("low", [0.0, 0.00001])
def test_prompt_with_a_zero_or_tiny_floor_reads_naturally(low: float) -> None:
    """(fork, Q406) 下限是 0 或极小值时不写「低于 0」「低于 1e-05」."""
    from amane.aggregate.unmask_llm import system_prompt

    text = system_prompt(low)
    assert "给每个候选都打接近 0 的低分." in text
    assert "1e-05" not in text and "低于 0)" not in text
