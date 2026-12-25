"""(fork) 短字段的 HTML 实体解码: 幂等, 全角写错的数字实体也解."""

import pytest

from amane.aggregate.engine import _decode_short_fields
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.crawlers.parsing import clean_string
from amane.utils.text import decode_entities, has_entity, normalize_long_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("A&amp;B", "A&B"),
        ("it&#39;s", "it's"),
        ("＆#12354;い", "あい"),
        ("&amp;amp;", "&"),
        ("no entity", "no entity"),
        ("5 < 6", "5 < 6"),
    ],
)
def test_decode_entities_is_idempotent(raw: str, expected: str) -> None:
    once = decode_entities(raw)
    assert once == expected
    assert decode_entities(once) == once


def test_has_entity() -> None:
    assert has_entity("a &amp; b") and has_entity("＆#39;") and not has_entity("a & b;")


def test_crawler_clean_string_decodes_fullwidth_entities() -> None:
    assert clean_string("＆#12354;い") == "あい"
    assert clean_string("a&nbsp;b") == "a b"


def test_short_fields_are_decoded_on_aggregation() -> None:
    meta = MediaMetadata(
        number="X-1",
        title="A&amp;B",
        studio="S&amp;T",
        series="＆#12354;",
        directors=["D&#39;s"],
        tags=["x&amp;y"],
        actors=[FilmActor(name="N&amp;M")],
    )
    _decode_short_fields(meta)
    assert (meta.title, meta.studio, meta.series) == ("A&B", "S&T", "あ")
    assert meta.directors == ["D's"] and meta.tags == ["x&y"] and meta.actors[0].name == "N&M"


@pytest.mark.parametrize("raw", ["好天气＆#9825;", "好天气&＃9825；", "好天气&#9825;", "好天气＆＃x2661;"])
def test_long_text_decodes_miswritten_entities(raw: str) -> None:
    assert normalize_long_text(raw) == "好天气♡"


def test_long_text_keeps_fullwidth_punctuation() -> None:
    assert normalize_long_text("甲＆乙；丙＃1") == "甲＆乙；丙＃1"
