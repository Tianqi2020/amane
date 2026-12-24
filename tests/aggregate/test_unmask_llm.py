"""打码还原的大模型裁决: 出题、答复解析、套答案 (大模型用假客户端)."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
    apply_rulings,
    askable,
    build_questions,
    build_user_prompt,
    cached_rulings,
    parse_rulings,
    resolve_with_llm,
)
from amane.enums import MetadataField

pytestmark = pytest.mark.usefixtures("no_minor_rule")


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
            q.id: UnmaskRuling(id=q.id, choice=self.choice, confidence=self.confidence, reason="上下文")
            for q in questions
        }


def test_questions_only_for_askable_spans() -> None:
    record = _record("痴●電車で女子●生と")  # 痴漢 (词表唯一) 已还原, 女子●生 中/校/高 待审
    [span_ok] = [s for s in record.spans if s.status is UnmaskStatus.REVIEW]
    assert askable(span_ok)
    [question] = build_questions([record])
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
        ('{"rulings": [{"id": 1, "choice": "校", "confidence": 0.9, "reason": "r"}]}', ("校", 0.9)),
        ('<think>x</think>{"rulings": [{"id": 1, "choice": "别的", "confidence": 0.9}]}', (None, 0)),  # 不在候选里
        ('{"rulings": [{"id": 1, "choice": null, "confidence": 0.2}]}', (None, 0.2)),
        ('{"rulings": [{"id": 9, "choice": "校", "confidence": 0.9}]}', "missing"),  # 题号不存在被忽略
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
        assert parsed is not None and (parsed[1].choice, parsed[1].confidence) == expected


def test_apply_rulings_respects_threshold_and_records_method() -> None:
    record = _record("女子●生")
    questions = build_questions([record])
    [done] = apply_rulings(
        [record], questions, {1: UnmaskRuling(id=1, choice="校", confidence=0.9, reason="制服")}, 0.8
    )
    [span] = done.spans
    assert done.restored == "女子校生" and span.status is UnmaskStatus.APPLIED
    assert span.method is UnmaskMethod.LLM and span.fill == "校" and span.confidence == 0.9 and "制服" in span.reason
    assert record.restored == "女子●生"  # 入参不改
    [low] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, choice="校", confidence=0.5)}, 0.8)
    assert low.restored == "女子●生" and low.spans[0].status is UnmaskStatus.REVIEW
    [none] = apply_rulings([record], questions, {1: UnmaskRuling(id=1, choice=None, confidence=0.99)}, 0.8)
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
    await resolve_with_llm(quiet, "N-1", "片名", [_record("痴●電車")], 0.8)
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
    [question] = build_questions([record])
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
    assert got[question.id].choice == "校" and got[question.id].reason == "制服"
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
