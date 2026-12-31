"""(fork) MGStage 现页没给评分时用网页存档旧页的评分."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from amane.aggregate.engine import _add_archived_mgs_score, _add_dmm_trailers_from_rescue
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


def test_stored_javtrailers_dmm_trailer_fills_an_empty_list() -> None:
    state = _state()
    state.result.trailer_urls, state.result.item_sources = [], {}
    dmm = "https://cc3001.dmm.co.jp/litevideo/freepv/a/abc/abc00001/abc00001_dmb_w.mp4"
    snaps = {"javtrailers": {"number": "ABC-001", "trailer_urls": ["https://media.javtrailers.com/x.mp4", dmm]}}

    _add_dmm_trailers_from_rescue(state, snaps)

    assert state.result.trailer_urls == [dmm]
