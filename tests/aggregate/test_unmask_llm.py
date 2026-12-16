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
    parse_rulings,
    resolve_with_llm,
)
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
            q.id: UnmaskRuling(id=q.id, choice=self.choice, confidence=self.confidence, reason="上下文")
            for q in questions
        }


def test_questions_only_for_askable_spans() -> None:
    record = _record("痴●電車で女子●生と")  # 痴漢 (词表唯一) 已还原, 女子●生 中/校/高 待审
    [span_ok] = [s for s in record.spans if s.status is UnmaskStatus.REVIEW]
    assert askable(span_ok)
    [question] = build_questions([record])
    assert question.options == ("中", "校", "高") and "女子●生" in question.window
    # 单一候选 (进审核只因紧挨字) / 来源写法不一 / 未成年词留给人定 的不问.
    assert not askable(span_ok.model_copy(update={"options": ["校"]}))
    assert not askable(span_ok.model_copy(update={"sources": {"dmm": "校"}}))
    assert not askable(span_ok.model_copy(update={"reason": "涉及未成年的词「女子校生」, 按设置留给人定"}))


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
