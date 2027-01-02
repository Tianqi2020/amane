"""(fork, Q308 / Q46) 改挑图规则的登记都在影片规则表里, 存量片由程序挑出来重做."""

from __future__ import annotations

import pytest

from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.lineage.rule_changes import RULE_CHANGES
from amane.lineage.rule_changes_movie import MOVIE_RULES, MOVIE_RULES_AFFECTED_ONLY

# 影片规则登记在两处: 影片规则表, 或通用规则表里 subject 为 movie 的条目.
_NAMES = {entry[0] for entry in MOVIE_RULES} | {change.id for change in RULE_CHANGES if change.subject == "movie"}


@pytest.mark.parametrize("name", ["cover-hd-first", "cover-hd-first-download", "duga-cover-fill"])
def test_cover_rule_is_registered_with_its_targets(name: str) -> None:
    assert name in _NAMES
    assert name in MOVIE_TARGETS
    assert name in MOVIE_RULES_AFFECTED_ONLY


def test_every_target_belongs_to_a_registered_rule() -> None:
    assert set(MOVIE_TARGETS) - _NAMES == set()
