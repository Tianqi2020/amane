"""(fork) MGStage 现页没给评分时用网页存档旧页的评分."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from amane.aggregate.engine import _add_archived_mgs_score
from amane.aggregate.models import SourcedScore


def _state(*scores: SourcedScore) -> Any:
    return SimpleNamespace(result=SimpleNamespace(scores=list(scores)), rescue_candidates=[])


_SNAPSHOTS = {"wayback_mgstage": {"number": "ABC-001", "score": 4.4, "score_max": 5}}


def test_stored_archive_score_is_counted() -> None:
    state = _state()

    _add_archived_mgs_score(state, _SNAPSHOTS)

    assert [item.site for item in state.result.scores] == ["wayback_mgstage"]


def test_live_page_score_is_not_counted_twice() -> None:
    state = _state(SourcedScore(site="mgstage", score=8.0))

    _add_archived_mgs_score(state, _SNAPSHOTS)

    assert [item.site for item in state.result.scores] == ["mgstage"]
