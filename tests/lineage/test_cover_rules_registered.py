"""(fork, Q308 / Q46) 改挑图规则的登记都在影片规则表里, 存量片由程序挑出来重做."""

from __future__ import annotations

import pytest

from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.lineage.rule_changes_movie import MOVIE_RULES, MOVIE_RULES_AFFECTED_ONLY

_NAMES = {entry[0] for entry in MOVIE_RULES}


@pytest.mark.parametrize("name", ["cover-hd-first", "cover-hd-first-download", "duga-cover-fill"])
def test_cover_rule_is_registered_with_its_targets(name: str) -> None:
    assert name in _NAMES
    assert name in MOVIE_TARGETS
    assert name in MOVIE_RULES_AFFECTED_ONLY


def test_every_target_belongs_to_a_registered_rule() -> None:
    assert set(MOVIE_TARGETS) - _NAMES == set()
