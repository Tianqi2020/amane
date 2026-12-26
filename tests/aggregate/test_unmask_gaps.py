"""打码段里 ● 与分隔符分开、词表补词与跨段填词、单一候选问模型、没有能填的词的 ● 按类别处理."""

import pytest

from amane.aggregate.unmask import (
    UNRECOGNIZED_COUNT,
    UNRECOGNIZED_GENERIC,
    UNRECOGNIZED_MARKS,
    UNRECOGNIZED_NAME,
    UNRECOGNIZED_PENDING,
    UNRECOGNIZED_PLACE,
    UNRECOGNIZED_SCHOOL,
    UNSEEN_REASON,
    DecisionAction,
    FieldUnmask,
    SpanDecision,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    mask_runs,
    unmask_text,
)
from amane.aggregate.unmask_llm import askable, build_questions
from amane.enums import MetadataField

S = UnmaskStatus
DEFAULT = UnmaskOptions()


def _spans(value: str) -> tuple[str, list[UnmaskSpan]]:
    return unmask_text(value, {}, DEFAULT)


def _asked(value: str) -> list[tuple[str, ...]]:
    got, spans = _spans(value)
    record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=got, spans=spans)
    return [q.options for q in build_questions([record])]


def test_bullet_mask_next_to_separator_is_judged_on_its_own() -> None:
    assert mask_runs("凌●×絶頂") == [(1, 2), (2, 3)]
    got, spans = _spans("章 凌●×絶頂")
    assert got == "章 凌辱×絶頂"
    assert [(s.masked, s.status) for s in spans] == [("●", S.APPLIED), ("×", S.KEPT)]


@pytest.mark.parametrize(
    ("value", "restored"),
    [("人妻×ギャル", "人妻×ギャル"), ("○×クイズ", "○×クイズ"), ("kawaii*", "kawaii*"), ("マ○コ", "マンコ")],
)
def test_separators_and_maker_words_behave_as_before(value: str, restored: str) -> None:
    assert _spans(value)[0] == restored


@pytest.mark.parametrize(
    ("value", "fill"),
    [
        ("オ●コ", "メ"),
        ("入りに恥●トレーニング", "辱"),
        ("撃のパワ●ラ映像", "ハ"),
        ("みストー●ング男", "キ"),
    ],
)
def test_added_words_are_asked_not_filled(value: str, fill: str) -> None:
    got, [span] = _spans(value)
    assert got == value
    assert (span.status, span.options, span.reason) == (S.REVIEW, [fill], UNSEEN_REASON)
    assert _asked(value) == [(fill,)]


def test_long_kanji_word_may_cover_two_masks() -> None:
    _, spans = _spans("組織に人●売●され")
    assert spans[0].options == ["身"] and spans[0].status is S.REVIEW


@pytest.mark.parametrize("value", ["女子大の恥●", "学園で人●売●される", "女子●×", "生中出し凌●×"])
def test_new_paths_keep_masks_near_school_words(value: str) -> None:
    got, spans = _spans(value)
    assert got == value
    assert (spans[0].status, spans[0].reason, spans[0].options, spans[0].suggestion) == (
        S.KEPT,
        UNRECOGNIZED_SCHOOL,
        [],
        None,
    )


@pytest.mark.parametrize(
    "hint",
    [
        *("生", "学", "校", "児", "園", "幼", "歳", "才", "娘", "少女", "女子", "少年", "思春期", "ロリ"),
        *("子供", "子ども", "こども", "ショタ", "未成年", "JK", "JC", "JS", "J●", "J○"),
    ],
)
def test_unknown_mask_near_every_school_word_is_kept(hint: str) -> None:
    for value in (f"{hint}、ぬ●ぬ", f"ぬ●ぬ、{hint}"):
        _, spans = _spans(value)
        [span] = [s for s in spans if value[s.start - 1] == "ぬ"]
        assert (span.status, span.reason) == (S.KEPT, UNRECOGNIZED_SCHOOL), value
        record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=value, spans=[span])
        assert build_questions([record]) == []


@pytest.mark.parametrize(
    ("value", "status", "reason"),
    [
        ("ぬ●●ぬ", S.KEPT, UNRECOGNIZED_GENERIC),
        ("練●区", S.KEPT, UNRECOGNIZED_PLACE),
        ("コッ●ロ", S.KEPT, UNRECOGNIZED_NAME),
        ("ぬ●万", S.KEPT, UNRECOGNIZED_COUNT),
        ("ぬ●ぬ", S.REVIEW, UNRECOGNIZED_PENDING),
    ],
)
def test_unknown_bullet_mask_by_kind(value: str, status: UnmaskStatus, reason: str) -> None:
    got, [span] = _spans(value)
    assert got == value
    assert (span.status, span.reason, span.options, span.suggestion) == (status, reason, [], None)


def test_counted_added_word_is_filled() -> None:
    assert _spans("W Ma○ko Device")[0] == "W Manko Device"


@pytest.mark.parametrize(("count", "status"), [(2, S.REVIEW), (3, S.KEPT)])
def test_many_unknown_masks_in_one_text_are_marks(count: int, status: UnmaskStatus) -> None:
    value = "ぬ●ぬ、散歩の記録と青空、" * count
    got, spans = _spans(value)
    assert got == value
    assert [s.status for s in spans] == [status] * count
    if status is S.KEPT:
        assert {s.reason for s in spans} == {UNRECOGNIZED_MARKS}


def _unseen(word: str, option: str) -> UnmaskSpan:
    return UnmaskSpan(
        start=1,
        end=2,
        masked="●",
        context="",
        status=S.REVIEW,
        options=[option],
        words=[word],
        reason=UNSEEN_REASON,
    )


@pytest.mark.parametrize(("word", "option"), [("ロリ", "リ"), ("幼妻", "妻"), ("女子高生", "子")])
def test_single_candidate_of_a_young_word_is_not_asked(word: str, option: str) -> None:
    assert not askable(_unseen(word, option))


def test_single_candidate_near_school_words_is_not_asked() -> None:
    assert askable(_unseen("恥辱", "辱"))
    record = FieldUnmask(
        field=MetadataField.TITLE, original="恥●の学園", restored="恥●の学園", spans=[_unseen("恥辱", "辱")]
    )
    assert build_questions([record]) == []


@pytest.mark.parametrize("value", ["ロ●×", "中●×", "ショ●×", "子●×", "少●×", "J●×", "小●×", "女子●×"])
def test_split_off_mask_of_a_young_word_stays_masked(value: str) -> None:
    got, spans = _spans(value)
    assert got == value
    assert (spans[0].status, spans[0].reason, spans[0].options, spans[0].fill) == (
        S.KEPT,
        UNRECOGNIZED_SCHOOL,
        [],
        None,
    )
    assert _asked(value) == []


@pytest.mark.parametrize(
    ("value", "source"),
    [("女子●×の話", "女子校×の話"), ("あの中●×の話", "あの中学×の話"), ("あのぬ●×の話", "あのぬ少×の話")],
)
def test_split_off_young_mask_ignores_source_text(value: str, source: str) -> None:
    got, spans = unmask_text(value, {"javbus": source.replace("ぬ少", "ぬ幼")}, DEFAULT)
    assert got == value
    assert (spans[0].status, spans[0].reason, spans[0].sources) == (S.KEPT, UNRECOGNIZED_SCHOOL, {})


@pytest.mark.parametrize("value", ["JKの恥●", "未成年の恥●", "子供の恥●", "JKにMa○ko"])
def test_added_words_stay_masked_near_young_hints(value: str) -> None:
    got, spans = _spans(value)
    assert got == value
    assert [(s.status, s.reason) for s in spans] == [(S.KEPT, UNRECOGNIZED_SCHOOL)]
    assert _asked(value) == []


@pytest.mark.parametrize("value", ["近●相●", "援●交際", "人●売●"])
def test_words_across_masks_are_never_filled_from_the_lexicon(value: str) -> None:
    got, spans = _spans(value)
    assert "親" not in got and "身" not in got
    if value == "援●交際":  # 只在一段打码里, 照原样判
        assert got == "援助交際"
    else:
        assert spans[0].status is S.REVIEW and spans[0].fill is None


def test_assisted_dating_word_does_not_span_masks() -> None:
    _, spans = _spans("援●交●")
    assert all(span.fill is None and "助" not in span.options for span in spans)


@pytest.mark.parametrize(
    ("value", "status", "reason"),
    [
        # 「人妻」不是量词, 「都市」「町内」不是行政区划.
        ("ぬ●人妻", S.REVIEW, UNRECOGNIZED_PENDING),
        ("都市のぬ●ぬ", S.REVIEW, UNRECOGNIZED_PENDING),
        ("町内のぬ●ぬ", S.REVIEW, UNRECOGNIZED_PENDING),
        ("港区のぬ●ぬ", S.KEPT, UNRECOGNIZED_PLACE),
    ],
)
def test_not_a_counter_or_district(value: str, status: UnmaskStatus, reason: str) -> None:
    _, [span] = _spans(value)
    assert (span.status, span.reason) == (status, reason)


def test_marks_are_dropped_before_manual_decisions_apply() -> None:
    value = "ぬ●ぬ、ね●ね、む●む"
    _, spans = _spans(value)
    assert [s.reason for s in spans] == [UNRECOGNIZED_MARKS] * 3
    mine = {(spans[0].start, "●"): SpanDecision(DecisionAction.FILL, "め")}
    got, after = unmask_text(value, {}, DEFAULT, decisions=mine)
    assert got == "ぬめぬ、ね●ね、む●む"
    assert [(s.status, s.reason) for s in after[1:]] == [(S.KEPT, UNRECOGNIZED_MARKS)] * 2
