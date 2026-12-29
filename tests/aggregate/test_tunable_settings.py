"""(fork) 纯函数模块里可调的数值 (``aggregate/tunables``): 改设置, 结果随之不同. 名字与片名全是编的."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest

from amane.aggregate import tunables
from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.actor_overview_pick import is_paragraph, is_thin_overview
from amane.aggregate.reissue_works import WorkIndex, WorkRecord
from amane.aggregate.series_gate import SeriesCensus
from amane.aggregate.single_source import off_era
from amane.config.manager import ActorScrapingConfig, HotSettings, ScrapingConfig


@pytest.fixture(autouse=True)
def _unbind() -> Iterator[None]:
    yield
    tunables.bind(None)


def _actor(**values: float) -> None:
    hot = HotSettings(actor_scraping=ActorScrapingConfig.model_validate(values))
    tunables.bind(lambda: hot)


def test_off_era_days() -> None:
    entity = ActorEntity(ids=frozenset({1}), first_work="2015-06-01", last_work="2016-03-01")
    _actor(off_era_before_days=10, off_era_after_days=10)
    assert off_era(entity, "2015-05-01") and off_era(entity, "2016-04-01")
    _actor(off_era_before_days=100, off_era_after_days=100)
    assert not off_era(entity, "2015-05-01") and not off_era(entity, "2016-04-01")


def test_overview_min_sentences_and_paragraph_chars() -> None:
    text = "趣味は料理。好きな色は白。"
    _actor(overview_min_sentences=2, overview_paragraph_chars=10)
    assert not is_thin_overview(text) and is_paragraph(text)
    _actor(overview_min_sentences=3, overview_paragraph_chars=50)
    assert is_thin_overview(text) and not is_paragraph(text)


def _cut_index() -> WorkIndex:
    day, older = date(2024, 1, 1), date(2020, 1, 1)
    cut = [WorkRecord(f"ZZC-{n:03}", day, "ある日", "片商", (("ZZB-1", older),), ()) for n in range(4)]
    kept = WorkRecord("ZZC-004", day, "ある日", "片商", (("ZZB-2", date(2025, 1, 1)),), ())
    unknown = WorkRecord("ZZC-100", day, "ある日", "片商", (), (("YYY-1", None),))
    plain = WorkRecord("ZZC-101", day, "ある日", "片商")
    return WorkIndex([*cut, kept, unknown, plain])


@pytest.mark.parametrize(("ratio", "samples", "cut"), [(0.8, 5, True), (0.9, 5, False), (0.8, 6, False)])
def test_recut_prefix_settings(ratio: float, samples: int, cut: bool) -> None:
    _actor(recut_prefix_ratio=ratio, recut_prefix_min_samples=samples, reissue_prefix_min_works=1000)
    assert (_cut_index().reissue("ZZC-100") is not None) is cut


@pytest.mark.parametrize(("ratio", "works", "voided"), [(0.5, 4, True), (0.9, 4, False), (0.5, 5, False)])
def test_reissue_prefix_settings(ratio: float, works: int, voided: bool) -> None:
    _actor(reissue_prefix_ratio=ratio, reissue_prefix_min_works=works, recut_prefix_min_samples=1000)
    assert (_cut_index().reissue("ZZC-101") is not None) is voided


@pytest.mark.parametrize(("chars", "share", "like"), [(12, 0.75, True), (30, 0.75, False), (12, 0.99, False)])
def test_series_near_settings(chars: int, share: float, like: bool) -> None:
    hot = HotSettings(scraping=ScrapingConfig(series_near_min_chars=chars, series_near_share=share))
    tunables.bind(lambda: hot)
    series = "架空の長いシリーズ名のテストです甲"
    title = "架空の長いシリーズ名のためしです甲 その後"
    assert SeriesCensus().needs_series_page(series, "AAA-001", [title]) is like


def test_thresholds_changed_on_a_prepared_index_take_effect() -> None:
    index = _cut_index()  # 进程内共享的同一个索引: 只改设置、没有新页
    _actor(recut_prefix_ratio=0.8, recut_prefix_min_samples=5, reissue_prefix_min_works=1000)
    assert index.reissue("ZZC-100") is not None
    _actor(recut_prefix_ratio=0.8, recut_prefix_min_samples=6, reissue_prefix_min_works=1000)
    assert index.reissue("ZZC-100") is None
    _actor(recut_prefix_min_samples=1000, reissue_prefix_ratio=0.5, reissue_prefix_min_works=4)
    assert index.reissue("ZZC-101") is not None
    _actor(recut_prefix_min_samples=1000, reissue_prefix_ratio=0.9, reissue_prefix_min_works=4)
    assert index.reissue("ZZC-101") is None
