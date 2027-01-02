"""打码还原不分 minor 类 (清单 A-33): 没有词表比对、没有单独标记, 这些词与别的词一样处理."""

import json
from importlib.resources import files

import pytest

from amane.aggregate import unmask, unmask_llm
from amane.aggregate import unmask_guards as guards
from amane.aggregate.unmask import (
    FieldUnmask,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    load_lexicon,
    unmask_text,
)
from amane.config.manager import HotSettings, UnmaskConfig
from amane.enums import MetadataField


def test_lexicon_has_no_minor_list() -> None:
    data = json.loads(files("amane.data").joinpath(unmask.LEXICON_FILE).read_bytes())
    assert "minor" not in data
    assert not hasattr(load_lexicon(), "minor")


def test_minor_handling_is_gone() -> None:
    assert "minor_words" not in UnmaskOptions.model_fields
    assert "minor_words" not in UnmaskConfig.model_fields
    assert "model_unanswered" not in UnmaskSpan.model_fields
    assert "minor" not in unmask_llm.UnmaskQuestion.__dataclass_fields__
    assert "unanswered" not in unmask_llm.UnmaskRuling.model_fields
    for name in ("could_be_minor", "_minor_word", "_minor_blocked", "_MINOR_REASON"):
        assert not hasattr(unmask, name), name


@pytest.mark.parametrize(
    ("value", "fill"),
    [
        ("マドンナのお●なさの残る顔", "幼"),  # 「幼…」开头的词
        ("いロ●", "リ"),  # 以前 minor 表里的词
        ("強請って●す場面", "犯"),  # 对照: 普通词
    ],
)
def test_weak_kana_treats_every_word_alike(value: str, fill: str) -> None:
    got, [span] = unmask_text(value, {}, UnmaskOptions())
    assert got == value
    assert (span.status, span.options, span.reason) == (UnmaskStatus.REVIEW, [fill], guards.ASK_MODEL_REASON)


def test_old_record_with_the_mark_reads_and_drops_it() -> None:
    restored, spans = unmask_text("女子●生と", {}, UnmaskOptions())
    record = FieldUnmask(field=MetadataField.TITLE, original="女子●生と", restored=restored, spans=spans)
    dumped = record.model_dump(mode="json")
    dumped["spans"][0]["model_unanswered"] = True
    again = FieldUnmask.model_validate(dumped)
    assert "model_unanswered" not in again.spans[0].model_dump()


def test_old_config_key_is_ignored() -> None:
    loaded = HotSettings.load_lenient({"unmask": {"minor_words": False, "lexicon_auto": False}})
    assert loaded.unmask.lexicon_auto is False
    assert "minor_words" not in loaded.unmask.model_dump()
