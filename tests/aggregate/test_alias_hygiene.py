"""(审计 P6) 站点别名写入前的清洁度过滤."""

from __future__ import annotations

from amane.aggregate.actor_identity import identity_key
from amane.aggregate.alias_hygiene import clean_site_aliases


def test_drops_series_words_same_key_duplicates_and_other_actors_display_names() -> None:
    kept, dropped = clean_site_aliases(
        "有岡みう",
        ["有冈みう", "有岡みう", "ありおか", "素人ホイホイZ 完全版", "ありおか", "別の人"],
        {identity_key("別の人")},
    )
    assert kept == ["ありおか"]
    assert {reason for _, reason in dropped} == {
        "same_key_as_display",
        "series_word",
        "duplicate_key",
        "other_actor_display_name",
    }


def test_generic_names_are_not_blocked_as_other_actors() -> None:
    kept, _ = clean_site_aliases("甲乙丙", ["はるか"], {identity_key("はるか")})
    assert kept == ["はるか"]
