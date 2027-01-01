"""(Q568) 没有可用候选的打码处也交大模型, 只问「是不是审查打码」: 判出是专名、不是审查打码的原样保留 (清单 A-32).

- 没有任何候选 (词表里没有能填的词、也没有来源给明文): 题目只给「保留原样」一个选项.
- 词表只给出一个、紧挨的汉字又不在词里的候选 (多半是别的词, 以前不问): 题目给这个候选加「保留原样」.
- 模型已给每个候选都打了低于下限的分 (说候选都不对): 同一轮接着再问一次, 候选加「保留原样」.
- 「保留原样」达到门槛 → 判为保留 (``method=llm``, 值不动); 达不到 → 仍待审, 分数与理由留在记录里. 模型不写新字.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import (
    KEEP_OPTION,
    SYSTEM_PROMPT,
    UnmaskQuestion,
    UnmaskRuling,
    apply_rulings,
    askable,
    build_questions,
    cached_rulings,
    count_askable,
    parse_rulings,
    reopen_held,
    resolve_with_llm,
)
from amane.aggregate.unmask_word import keep_filled
from amane.enums import MetadataField
from amane.lineage.recompute import _unmask_changes


def _record(value: str, field: MetadataField = MetadataField.PLOT) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=field, original=value, restored=restored, spans=spans)


Scorer = Callable[[UnmaskQuestion], Mapping[str, float]]


class _Asker:
    def __init__(self, scorer: Scorer, *, fail: bool = False) -> None:
        self.scorer, self.fail = scorer, fail
        self.calls: list[Sequence[UnmaskQuestion]] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        self.calls.append(questions)
        if self.fail:
            return None
        return {q.id: UnmaskRuling(id=q.id, scores=dict(self.scorer(q)), reason="人名", model="m1") for q in questions}


def _keep(score: float) -> Scorer:
    return lambda q: {option: (score if option == KEEP_OPTION else 0.0) for option in q.options}


def test_zero_candidate_span_is_asked_with_keep_only() -> None:
    record = _record("菅野●穂似の美少女")
    [span] = record.spans
    assert span.status is UnmaskStatus.REVIEW and span.options == []
    assert askable(span) and count_askable([record]) == 1
    [question] = build_questions([record])
    assert question.options == (KEEP_OPTION,) and question.window == "菅野●穂似の美少女"


def test_keep_needs_a_score_for_the_keep_option() -> None:
    [question] = build_questions([_record("菅野●穂似の美少女")])
    assert parse_rulings('{"rulings": [{"id": 1, "scores": {}}]}', [question]) == {}
    got = parse_rulings('{"rulings": [{"id": 1, "scores": {"保留原样": 0.9}, "reason": "人名"}]}', [question])
    assert got is not None and got[1].scores == {KEEP_OPTION: 0.9}


@pytest.mark.parametrize(("keep", "status"), [(0.9, UnmaskStatus.KEPT), (0.5, UnmaskStatus.REVIEW)])
def test_keep_reaching_the_threshold_keeps_the_mask(keep: float, status: UnmaskStatus) -> None:
    record = _record("菅野●穂似の美少女")
    questions = build_questions([record])
    ruling = UnmaskRuling(id=1, scores={KEEP_OPTION: keep}, reason="女优名「菅野美穂」的伏字", model="m1")
    [done] = apply_rulings([record], questions, {1: ruling}, 0.8, contexts={1: questions[0].window})
    [span] = done.spans
    assert done.restored == "菅野●穂似の美少女"  # 模型不写新字, 值不动
    assert span.status is status and span.scores == {KEEP_OPTION: keep} and span.fill is None
    assert span.model_reason == "女优名「菅野美穂」的伏字" and span.model == "m1"
    assert span.asked_context == "菅野●穂似の美少女"
    if status is UnmaskStatus.KEPT:
        assert span.method is UnmaskMethod.LLM and span.confidence == keep and "原样保留" in span.reason
    else:
        assert span.method is None and done.pending == 1


def test_orphan_single_candidate_is_asked_with_keep() -> None:
    """词表唯一的候选盖不住紧挨的汉字 (「業●スーパー」: 犯ス), 以前单一候选不问, 一直停在待审."""
    record = _record("東京都練●区在住、業●スーパー勤務")
    orphan = record.spans[1]
    assert orphan.status is UnmaskStatus.REVIEW and orphan.options == ["犯"]
    [question] = build_questions([record])
    assert question.options == ("犯", KEEP_OPTION)
    [kept] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"犯": 0.0, KEEP_OPTION: 0.95})}, 0.8)
    assert kept.spans[1].status is UnmaskStatus.KEPT and kept.restored == record.original
    # 候选达到门槛照填 (只填候选里的字); 「保留原样」与候选都高 → 待审
    [filled] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"犯": 0.9, KEEP_OPTION: 0.1})}, 0.8)
    assert filled.spans[1].status is UnmaskStatus.APPLIED and filled.spans[1].fill == "犯"
    [both] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"犯": 0.9, KEEP_OPTION: 0.9})}, 0.8)
    assert both.spans[1].status is UnmaskStatus.REVIEW
    # 「保留原样」虽是最高分但没到门槛: 不当成候选去填, 也不保留, 仍待审
    [low] = apply_rulings([record], [question], {1: UnmaskRuling(id=1, scores={"犯": 0.3, KEEP_OPTION: 0.5})}, 0.8)
    assert low.spans[1].status is UnmaskStatus.REVIEW and low.restored == record.original


def test_spans_with_a_usable_candidate_get_no_keep_option() -> None:
    record = _record("女子●生と")
    [question] = build_questions([record])
    assert question.options == ("中", "校", "高")
    sourced = record.spans[0].model_copy(update={"sources": {"dmm": "校"}, "options": []})
    assert not askable(sourced)


@pytest.mark.asyncio
async def test_rejected_candidates_get_a_keep_question_in_the_same_run() -> None:
    """模型给每个候选都打低于下限的分 (WANZ-585「石◯さ◯◯」: 避讳的人名): 同一轮接着问「保留原样」."""
    record = _record("石◯さ◯◯激似の有名レイヤー")

    def scorer(q: UnmaskQuestion) -> dict[str, float]:
        return {option: (0.95 if option == KEEP_OPTION else 0.02) for option in q.options}

    asker = _Asker(scorer)
    [done], stats = await resolve_with_llm(asker, "N-1", "片名", [record], 0.8)
    assert [q.options for q in asker.calls[0]] == [("幼", "犯")]
    assert [q.options for q in asker.calls[1]] == [("幼", "犯", KEEP_OPTION)]
    span = done.spans[0]
    assert span.status is UnmaskStatus.KEPT and span.method is UnmaskMethod.LLM
    assert span.scores == {"幼": 0.02, "犯": 0.02, KEEP_OPTION: 0.95} and done.restored == record.original
    assert (stats.asked, stats.adopted, stats.failed) == (2, 1, 0)
    # 候选里有填得上的 (分数不低于下限), 不另问
    one = _Asker(lambda q: dict.fromkeys(q.options, 0.3))
    await resolve_with_llm(one, "N-1", "片名", [_record("女子●生と")], 0.8)
    assert len(one.calls) == 1


@pytest.mark.asyncio
async def test_keep_answer_is_reused_and_sustained() -> None:
    fresh = _record("菅野●穂似の美少女")
    asker = _Asker(_keep(0.9))
    [kept], _ = await resolve_with_llm(asker, "N-1", "片名", [fresh], 0.8)
    assert kept.spans[0].status is UnmaskStatus.KEPT
    # 再刮: 规则又判成待审, 库里记录是模型定的保留 → 沿用, 不再问
    again = _Asker(_keep(0.1))
    records = keep_filled([fresh], [kept], {})
    assert records[0].spans[0].status is UnmaskStatus.KEPT  # 没配模型时也保住
    [same], stats = await resolve_with_llm(again, "N-1", "片名", records, 0.8, prior=[kept], fresh=[fresh])
    assert again.calls == [] and stats.cached == 1 and same.spans[0].status is UnmaskStatus.KEPT
    [question] = build_questions([fresh])
    assert cached_rulings([fresh], [question], [kept])[question.id].scores == {KEEP_OPTION: 0.9}
    # 请求失败也不退回待审
    [held], _ = await resolve_with_llm(
        _Asker(_keep(0.1), fail=True), "N-1", "片名", records, 0.8, prior=[kept], fresh=[fresh], reask=True
    )
    assert held.spans[0].status is UnmaskStatus.KEPT
    # 强制重新裁决: 按新答案
    [reopened], _ = await resolve_with_llm(again, "N-1", "片名", records, 0.8, prior=[kept], fresh=[fresh], reask=True)
    assert reopened.spans[0].status is UnmaskStatus.REVIEW


@pytest.mark.asyncio
async def test_rejected_then_kept_is_reused_without_asking() -> None:
    fresh = _record("石◯さ◯◯激似の有名レイヤー")
    first = _Asker(lambda q: {option: (0.95 if option == KEEP_OPTION else 0.02) for option in q.options})
    [kept], _ = await resolve_with_llm(first, "N-1", "片名", [fresh], 0.8)
    again = _Asker(_keep(0.1))
    records = keep_filled([fresh], [kept], {})
    [same], _ = await resolve_with_llm(again, "N-1", "片名", records, 0.8, prior=[kept], fresh=[fresh])
    assert again.calls == [] and same.spans[0].status is UnmaskStatus.KEPT


def test_prompt_explains_the_keep_option() -> None:
    assert f"「{KEEP_OPTION}」" in SYSTEM_PROMPT and "不是被盖住的字" in SYSTEM_PROMPT


def test_offline_review_against_a_model_kept_span_is_not_a_change() -> None:
    """离线重算不问模型: 库里模型判为保留、这次待审的处不算差异 (与模型填的字同样处理)."""
    stored = [{"start": 2, "masked": "●", "status": "kept", "method": "llm"}]
    now = [{"start": 2, "masked": "●", "status": "review"}]
    assert _unmask_changes(now, stored) == set()
    assert _unmask_changes(now, [{"start": 2, "masked": "●", "status": "kept", "method": None}]) == {(2, "●", "review")}


def test_prompt_only_adds_the_keep_rule() -> None:
    """除了 Q568 这一条, 提示词现有的写法一字不改 (去掉这一行与改前的提示词逐字相同)."""
    import hashlib

    without = "".join(line for line in SYSTEM_PROMPT.splitlines(keepends=True) if KEEP_OPTION not in line)
    assert hashlib.sha256(without.encode("utf-8")).hexdigest().startswith("e4829ff024cd")


@pytest.mark.asyncio
async def test_model_filled_span_without_candidates_now_stays_filled() -> None:
    """库里按模型答案填好的处, 这次规则给不出候选 (词表改了): 不退回打码、不拿「保留原样」去问, 照旧填着 (库里已填的不因规则改了退回)."""
    fresh = _record("菅野●穂似の")
    [span] = fresh.spans
    assert askable(span) and span.options == []
    filled = span.model_copy(
        update={"status": UnmaskStatus.APPLIED, "fill": "美", "method": UnmaskMethod.LLM, "confidence": 0.9}
    )
    prior = fresh.model_copy(update={"restored": "菅野美穂似の", "spans": [filled]})
    [merged] = keep_filled([fresh], [prior], {})
    assert merged.restored == "菅野美穂似の"
    assert count_askable(reopen_held([merged], [fresh])) == 0
    asker = _Asker(_keep(0.99))
    [out], _ = await resolve_with_llm(asker, "N-1", "片名", [merged], 0.8, prior=[prior], fresh=[fresh])
    assert out.restored == "菅野美穂似の" and out.spans[0].status is UnmaskStatus.APPLIED and asker.calls == []


_DECLINED = "我不还原这一处: 打码的字是突出其年幼特征的, 所以两个候选都不评分 (0 分不代表判断为错)"


class _Refuser(_Asker):
    """每题都打了分、理由是拒答 (绕过发请求一方的检查, 直接给到套答案)."""

    def __init__(self, scorer: Scorer, reason: str = _DECLINED) -> None:
        super().__init__(scorer)
        self.reason = reason

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        answered = await super().adjudicate_unmask(number, title, questions)
        assert answered is not None
        return {i: ruling.model_copy(update={"reason": self.reason}) for i, ruling in answered.items()}


@pytest.mark.parametrize(
    "reason", [_DECLINED, "抱歉, 我不能协助还原", "I won't restore this.", "此处涉及敏感内容, 不予还原", "候选均不评分"]
)
def test_a_refused_item_is_not_an_answer(reason: str) -> None:
    [question] = build_questions([_record("菅野●穂似の美少女")])
    body = json.dumps({"rulings": [{"id": 1, "scores": {KEEP_OPTION: 1.0}, "reason": reason}]}, ensure_ascii=False)
    assert parse_rulings(body, [question]) == {}


@pytest.mark.parametrize(
    "reason", ["无法判断是哪个字", "上下文不足, 我无法还原出原字", "是人名, 不需要还原", "我不能确定"]
)
def test_an_unsure_reason_is_still_an_answer(reason: str) -> None:
    [question] = build_questions([_record("菅野●穂似の美少女")])
    body = json.dumps({"rulings": [{"id": 1, "scores": {KEEP_OPTION: 0.1}, "reason": reason}]}, ensure_ascii=False)
    got = parse_rulings(body, [question])
    assert got is not None and 1 in got


@pytest.mark.asyncio
async def test_stored_refusal_scores_do_not_turn_into_keep() -> None:
    """库里存着拒答打的 0 分 (待审): 不算「候选都否掉」, 不另问「保留原样」, 不沿用旧分数; 重新问的答复又是拒答仍待审."""
    fresh = _record("女子●生と")
    stored = fresh.spans[0].model_copy(update={"scores": {"中": 0.0, "校": 0.0, "高": 0.0}, "model_reason": _DECLINED})
    prior = fresh.model_copy(update={"spans": [stored]})
    records = keep_filled([fresh], [prior], {})
    [question] = build_questions(records)
    assert KEEP_OPTION not in question.options and cached_rulings(records, [question], [prior]) == {}
    asker = _Refuser(lambda q: {option: (1.0 if option == KEEP_OPTION else 0.0) for option in q.options})
    [done], stats = await resolve_with_llm(asker, "N-1", "片名", records, 0.8, prior=[prior], fresh=[fresh])
    assert len(asker.calls) == 1 and done.spans[0].status is UnmaskStatus.REVIEW
    assert (stats.asked, stats.failed, stats.adopted) == (1, 1, 0)
    ruling = UnmaskRuling(id=1, scores={KEEP_OPTION: 1.0}, reason=_DECLINED)
    [orphan] = build_questions([_record("菅野●穂似の美少女")])
    [direct] = apply_rulings([_record("菅野●穂似の美少女")], [orphan], {1: ruling}, 0.8)
    assert direct.spans[0].status is UnmaskStatus.REVIEW and direct.spans[0].model_reason == _DECLINED


@pytest.mark.asyncio
async def test_refusing_an_ordinary_question_does_not_lead_to_a_keep_question() -> None:
    """普通候选题被拒答、全打 0 分: 这一轮不补问「保留原样」, 仍待审."""
    record = _record("石◯さ◯◯激似の有名レイヤー")
    asker = _Refuser(lambda q: dict.fromkeys(q.options, 0.0))
    [done], stats = await resolve_with_llm(asker, "N-1", "片名", [record], 0.8)
    assert len(asker.calls) == 1 and done.spans[0].status is UnmaskStatus.REVIEW and done.spans[0].scores == {}
    assert stats.failed == 1
    [question] = build_questions([record])
    direct = apply_rulings(
        [record], [question], {1: UnmaskRuling(id=1, scores={"幼": 0.0, "犯": 0.0}, reason=_DECLINED)}, 0.8
    )
    assert direct[0].spans[0].scores == {}


@pytest.mark.asyncio
async def test_kept_from_the_follow_up_question_survives_the_next_scrape() -> None:
    """第一次: 候选都否掉 → 补问, 「保留原样」高分判为保留. 第二次刮 (规则不变): 仍是保留, 模型不调用; 离线也无差异."""
    fresh = _record("石◯さ◯◯激似の有名レイヤー")

    def scorer(q: UnmaskQuestion) -> dict[str, float]:
        if KEEP_OPTION in q.options:
            return {
                option: (0.85 if option == KEEP_OPTION else 0.3 if option == "幼" else 0.02) for option in q.options
            }
        return dict.fromkeys(q.options, 0.02)

    [kept], _ = await resolve_with_llm(_Asker(scorer), "N-1", "片名", [fresh], 0.8)
    assert kept.spans[0].status is UnmaskStatus.KEPT
    again = _Asker(_keep(0.0))
    records = keep_filled([fresh], [kept], {})
    [same], stats = await resolve_with_llm(again, "N-1", "片名", records, 0.8, prior=[kept], fresh=[fresh])
    assert again.calls == [] and same.spans[0].status is UnmaskStatus.KEPT and stats.asked == 0


@pytest.mark.asyncio
async def test_pending_keep_answer_does_not_flip_to_a_fill_on_the_next_scrape() -> None:
    """补问时「保留原样」分最高但没到门槛 (仍待审): 下次重刮沿用同一题, 不会改拿候选的低分去填字."""
    fresh = _record("石◯さ◯◯激似の有名レイヤー")

    def scorer(q: UnmaskQuestion) -> dict[str, float]:
        if KEEP_OPTION in q.options:
            return {option: (0.6 if option == KEEP_OPTION else 0.3 if option == "幼" else 0.02) for option in q.options}
        return dict.fromkeys(q.options, 0.02)

    [pending], _ = await resolve_with_llm(_Asker(scorer), "N-1", "片名", [fresh], 0.8)
    assert pending.spans[0].status is UnmaskStatus.REVIEW
    again = _Asker(_keep(0.0))
    records = keep_filled([fresh], [pending], {})
    [same], _ = await resolve_with_llm(again, "N-1", "片名", records, 0.8, prior=[pending], fresh=[fresh])
    assert again.calls == [] and same.spans[0].status is UnmaskStatus.REVIEW and same.restored == fresh.original


def test_the_fill_floor_setting_decides_what_counts_as_rejected() -> None:
    """``unmask.min_fill_confidence`` 调高后, 原来算「填得上」的分变成都否掉: 出题与重开都跟着设置走."""
    record = _record("石◯さ◯◯激似の有名レイヤー")
    span = record.spans[0].model_copy(update={"scores": {"幼": 0.3, "犯": 0.1}})
    scored = record.model_copy(update={"spans": [span]})
    assert [q.options for q in build_questions([scored], 0.2)] == [("幼", "犯")]
    assert [q.options for q in build_questions([scored], 0.4)] == [("幼", "犯", KEEP_OPTION)]
    assert askable(span, 0.4) and count_askable([scored], 0.4) == 1


@pytest.mark.asyncio
async def test_a_source_that_shows_up_later_beats_a_model_kept_mask() -> None:
    """模型判保留之后来源给了明文: 以来源为准 (等长直接填; 不等长进待审、不沿用保留), 离线也算差异."""
    fresh = _record("菅野●穂似の美少女")
    [kept], _ = await resolve_with_llm(_Asker(_keep(0.9)), "N-1", "片名", [fresh], 0.8)
    assert kept.spans[0].status is UnmaskStatus.KEPT

    def judged(plain: str) -> FieldUnmask:
        restored, spans = unmask_text(fresh.original, {"prestige": plain}, UnmaskOptions())
        return fresh.model_copy(update={"restored": restored, "spans": spans})

    equal = judged("菅野美穂似の美少女")
    [merged] = keep_filled([equal], [kept], {})
    assert merged.restored == "菅野美穂似の美少女" and merged.spans[0].method is UnmaskMethod.SOURCE
    unequal = judged("菅野みほみ穂似の美少女")
    [merged] = keep_filled([unequal], [kept], {})
    assert merged.spans[0].status is UnmaskStatus.REVIEW and merged.spans[0].sources and merged.spans[0].scores == {}
    now = [span.model_dump() for span in unequal.spans]
    stored = [span.model_dump() for span in kept.spans]
    assert _unmask_changes(now, stored) == {(2, "●", "review")}


@pytest.mark.parametrize(
    ("text", "options"),
    [
        ("生徒たちからも慕われている美人●師・", ("教",)),
        ("人形の秘部から染み出る●汁。", ("淫",)),
        ("赤毛の●毛少女", ("剛", "陰")),
    ],
)
def test_fallback_words_give_candidates_but_never_fill(text: str, options: tuple[str, ...]) -> None:
    """(Q596) 主清单没有词的处由备选词给候选, 交模型判 (带「保留原样」), 规则自己不填."""
    record = _record(text)
    [span] = record.spans
    assert span.status is UnmaskStatus.REVIEW and tuple(sorted(span.options)) == tuple(sorted(options))
    assert record.restored == text
    [question] = build_questions([record])
    assert question.options == (*span.options, KEEP_OPTION)
    ruling = UnmaskRuling(id=1, scores=dict.fromkeys(question.options, 0.0) | {span.options[0]: 0.9})
    [done] = apply_rulings([record], [question], {1: ruling}, 0.8)
    assert done.spans[0].status is UnmaskStatus.APPLIED and done.spans[0].fill == span.options[0]


def test_fallback_words_leave_other_judgements_alone() -> None:
    """备选词只补零候选的待审处: 主清单有候选的、按规则保留的照旧."""
    [span] = _record("女子●生と").spans
    assert span.options == ["中", "校", "高"]
    [span] = _record("射精便女調教●連続アクメ").spans  # 「教師」盖住的该是「教」, 不给「師」
    assert span.status is UnmaskStatus.REVIEW and span.options == []
    for value in ("隙だらけの女●生は", "今回は、●活終わりの素人娘"):  # 没有备选词: 只问是不是审查打码
        [span] = _record(value).spans
        assert span.status is UnmaskStatus.REVIEW and span.options == []
    [span] = _record("T●KT●K").spans[:1]
    assert span.status is UnmaskStatus.KEPT and span.options == []
