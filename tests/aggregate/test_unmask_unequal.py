"""(Q524) 同片别的来源在打码处写了字数不同的明文: 这处 ● 是站点打码, 不是片商的泛指占位, 进审核并列出来源写法 (清单 A-32).

DMM 把系列「女子マネージャーは、僕達の性処理ペット。」打成「●●は、僕達の性処理ペット。」, prestige、mgstage 写的是明文. 明文与打码字数不同,
不能按位直接填 (A-32 只有等长、非打码位逐字相同的来源明文才直接用), 以前当「连着两个以上打码字, 片商写的泛指占位」保留, 不交模型也不进审核.
片商自己写的 ○○ 空位照旧保留.

(用户 12-31) 只限系列名、只限同片官方站 (prestige、mgstage): 它们给了字数不同的明文时直接取官方写法.
"""

from __future__ import annotations

import pytest

from amane.aggregate.unmask import (
    OFFICIAL_SERIES_REASON,
    UNEQUAL_SOURCE_REASON,
    UNRECOGNIZED_GENERIC,
    UNRECOGNIZED_PLACEHOLDER,
    FieldUnmask,
    SourceGrade,
    UnmaskMethod,
    UnmaskOptions,
    UnmaskStatus,
    unmask_text,
    unmask_value,
)
from amane.aggregate.unmask_llm import askable
from amane.aggregate.unmask_word import keep_filled
from amane.enums import MetadataField

SERIES = "●●は、僕達の性処理ペット。"
PLAIN = "女子マネージャーは、僕達の性処理ペット。"


def test_unequal_plain_text_from_the_same_film_goes_to_review() -> None:
    restored, [span] = unmask_text(SERIES, {"prestige": PLAIN, "mgstage": PLAIN}, UnmaskOptions())
    assert restored == SERIES  # 字数不同不能按位填, 值不动
    assert span.status is UnmaskStatus.REVIEW and span.reason == UNEQUAL_SOURCE_REASON
    assert span.sources == {"prestige": "女子マネージャー", "mgstage": "女子マネージャー"}
    assert span.grade is SourceGrade.MAKER and span.options == [] and span.fill is None
    assert not askable(span)  # 不让模型写字数不同的字, 留给人定


def test_without_any_source_it_is_still_a_generic_placeholder() -> None:
    _, [span] = unmask_text(SERIES, {}, UnmaskOptions())
    assert (span.status, span.reason) == (UnmaskStatus.KEPT, UNRECOGNIZED_GENERIC)


def test_maker_placeholders_stay_kept() -> None:
    """片商自己写的 ○○ 空位 (「○○を、飼いならす」) 照旧保留, 别的来源写什么都不管."""
    _, [span] = unmask_text("○○を、飼いならす", {"prestige": "あの娘を、飼いならす"}, UnmaskOptions())
    assert (span.status, span.reason) == (UnmaskStatus.KEPT, UNRECOGNIZED_PLACEHOLDER)


def test_equal_length_plain_text_is_still_filled_directly() -> None:
    restored, [span] = unmask_text(
        "●●は、僕達の性処理ペット。", {"prestige": "後輩は、僕達の性処理ペット。"}, UnmaskOptions()
    )
    assert restored == "後輩は、僕達の性処理ペット。" and span.status is UnmaskStatus.APPLIED


def test_unequal_text_needs_both_sides_to_line_up() -> None:
    """对方在打码两侧不是紧挨着相同片段 (改写过的句子), 或夹着的是打码 / 空白 / 符号, 都不算."""
    for other in ("女子マネージャーが、僕達のペット。", "●●●は、僕達の性処理ペット。", "♡♡♡は、僕達の性処理ペット。"):
        _, [span] = unmask_text(SERIES, {"prestige": other}, UnmaskOptions())
        assert (span.status, span.reason) == (UnmaskStatus.KEPT, UNRECOGNIZED_GENERIC), other


def test_lexicon_candidates_keep_their_own_path() -> None:
    """词表有候选的打码 (「女子●生」) 照旧按候选交模型判, 别的来源的不等长写法不改它的判定."""
    _, [span] = unmask_text("女子●生と", {"prestige": "女子高校生と"}, UnmaskOptions())
    assert span.options == ["中", "校", "高"] and span.reason != UNEQUAL_SOURCE_REASON


@pytest.mark.parametrize("site", ["prestige", "mgstage"])
def test_official_series_writing_is_taken_directly(site: str) -> None:
    raw = {"dmm": {"series": SERIES}, site: {"series": PLAIN}}
    restored, [span] = unmask_value(SERIES, raw, MetadataField.SERIES, "dmm", UnmaskOptions())
    assert restored == PLAIN
    assert (span.status, span.method, span.reason) == (
        UnmaskStatus.APPLIED,
        UnmaskMethod.SOURCE,
        OFFICIAL_SERIES_REASON,
    )
    assert span.fill == "女子マネージャー" and span.sources == {site: span.fill} and (span.start, span.end) == (0, 2)


@pytest.mark.parametrize(
    ("field", "raw"),
    [
        (MetadataField.SERIES, {"javbus": {"series": PLAIN}}),  # 非官方站
        (
            MetadataField.SERIES,
            {"prestige": {"series": PLAIN}, "mgstage": {"series": "後輩ちゃんは、僕達の性処理ペット。"}},
        ),
        (MetadataField.TITLE, {"prestige": {"title": PLAIN}}),  # 只限系列名
    ],
)
def test_other_unequal_writings_still_go_to_review(field: MetadataField, raw: dict[str, dict[str, object]]) -> None:
    restored, [span] = unmask_value(SERIES, raw, field, "dmm", UnmaskOptions())
    assert restored == SERIES and (span.status, span.reason) == (UnmaskStatus.REVIEW, UNEQUAL_SOURCE_REASON)


def test_official_series_fill_is_sustained_when_the_source_goes_away() -> None:
    """库里已填的不因来源快照没了退回打码 (与别的自动填字一样)."""

    def judged(raw: dict[str, dict[str, object]]) -> FieldUnmask:
        restored, spans = unmask_value(SERIES, raw, MetadataField.SERIES, "dmm", UnmaskOptions())
        return FieldUnmask(field=MetadataField.SERIES, original=SERIES, restored=restored, spans=spans)

    [merged] = keep_filled([judged({})], [judged({"prestige": {"series": PLAIN}})], {})
    assert merged.restored == PLAIN and merged.spans[0].status is UnmaskStatus.APPLIED
