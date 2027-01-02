"""(fork) B 卡第 8 组 16 条台账的验收用例. 名字与番号都是编的 (标明真实番号的除外)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

import pytest
from pydantic import ValidationError

from amane.aggregate import aggregate, frozen_snapshots
from amane.aggregate.identity import Dimension, build_views, compare_views, reissue_of
from amane.aggregate.release_dates import source_of
from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import UnmaskQuestion, UnmaskRuling, resolve_with_llm
from amane.api.models.costars import CostarGroupDecisionRequest
from amane.api.models.facet_dedup_reviews import FacetDedupBatchConfirmRequest
from amane.config.manager import HotSettings
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.same_number import Candidate, norm_text, select_by_evidence
from amane.db.models import TaskType
from amane.db.repos import facet_helpers, facets
from amane.enums import Language, MetadataField
from amane.handlers.translate_terms import film_terms
from amane.llm.translation_check import _number_issues
from amane.parsing.genre_canon import GenreCanonicalizer, Outcome
from amane.scheduler.offline_lane import OfflineLane
from tests.aggregate.moon_data import file_duration
from tests.aggregate.test_engine import FailingCrawler, MockCrawler


def _meta(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_q594_failing_main_site_keeps_its_fields_over_another_sites_values() -> None:
    stored = {"dmm": {"number": "ABC-001", "title": "dmm 旧题"}}
    crawlers = {"dmm": FailingCrawler(), "javbus": MockCrawler(_meta("ABC-001", title="别站题"))}
    with frozen_snapshots(stored):
        result = await aggregate(SearchQuery("ABC-001"), crawlers, defaultdict(lambda: list(crawlers)), cache=None)
    assert result.metadata.title == "dmm 旧题"
    assert result.metadata.field_sources["title"] == "dmm"


@pytest.mark.parametrize(
    ("actor", "aliases", "plot", "name"),
    [
        ("架空ひな", ["Hina Kakuu"], "Hina Kakuu is ready.", "Hina Kakuu"),
        ("東条架澪", ["架澪さん"], "架澪の出張。", "架澪"),
    ],
)
def test_q518_film_plot_keeps_the_casts_own_name(actor: str, aliases: list[str], plot: str, name: str) -> None:
    required, _, _ = film_terms([actor], [], aliases, [], plot)
    assert name in required


@pytest.mark.parametrize(
    ("source", "translated"),
    [("2019年に発売、30人が出演。", "2018年发售，30人出演。"), ("全部で48発。", "一共很多发。")],
)
def test_q519_film_plot_numbers_are_compared(source: str, translated: str) -> None:
    assert _number_issues(translated, source)


def test_q453_own_kana_name_alone_in_the_plot_is_required() -> None:
    """Q453 数据段里的专名保护: 单写的本人假名名必需 (重判记录、迁移回填各有用例在 tests/handlers, tests/db)."""
    required, _, _ = film_terms(["架空ひな"], [], [], [], "ひなの一日。")
    assert "ひな" in required


def test_q297_disc_date_before_streaming_is_not_a_conflict() -> None:
    views = build_views(
        [
            ("dmm", _meta("ABC-002", release_physical="2006-07-05")),
            ("r18dev", _meta("ABC-002", release_digital="2007-03-21")),
        ]
    )
    assert Dimension.DATE not in compare_views(*views).conflict


def test_q311_reissue_page_counts_as_the_same_film() -> None:
    """Q311: 再贩页只有日期 (和片商) 不同、标题片长一致: 认同一部 (链接编号照用), 不当另一部片."""
    old = _meta("URFD-005", title="架空の長い作品題名その一", release="2019-07-05", runtime=240, studio="甲")
    again = _meta("URFD-005", title="架空の長い作品題名その一", release="2022-01-05", runtime=240, studio="乙")
    original, reissue = build_views([("dmm", old), ("javdb", again)])
    assert Dimension.DATE in compare_views(original, reissue).conflict
    assert reissue_of(reissue, [original])


def test_q381_category_labels_are_one_table() -> None:
    specs = {**facet_helpers.LINK_FACETS, **facet_helpers.SCALAR_FACETS}
    assert {kind: spec.label for kind, spec in specs.items()} == facets._FACET_LABELS


class _Asker:
    """给两个候选都打高分: 超过一个达到门槛, 那一处退回待审."""

    def __init__(self, *chosen: str) -> None:
        self.chosen = chosen

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling]:
        return {
            q.id: UnmaskRuling(id=q.id, scores=dict.fromkeys(self.chosen, 0.95), reason="上下文") for q in questions
        }


def _record(value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)


@pytest.mark.asyncio
async def test_q410_a_filled_span_sent_back_to_review_is_not_counted_as_adopted() -> None:
    fresh = _record("女子●生")
    [held], _ = await resolve_with_llm(_Asker("校"), "N-1", "片名", [fresh], 0.8)
    assert held.spans[0].status is UnmaskStatus.APPLIED
    [after], stats = await resolve_with_llm(
        _Asker("校", "高"), "N-1", "片名", [held], 0.8, [held], fresh=[fresh], reask=True
    )
    assert after.spans[0].status is UnmaskStatus.REVIEW
    assert stats.adopted == 0


def test_q566_photo_bonus_entry_picks_the_closest_runtime() -> None:
    title = norm_text("題 出演者")
    cands = [Candidate("a", 150, year=2025, title=title), Candidate("b", 146, year=2025, title=title)]
    assert select_by_evidence(cands, file_duration(146.4)).key == "b"


def test_q131_user_decided_mapping_comes_from_the_program() -> None:
    decision = GenreCanonicalizer(Language.ZH_CN).decide("寝取り・寝取られ・NTR")
    assert (decision.outcome, decision.name) == (Outcome.MAPPED, "NTR")


def test_q364_legacy_nfo_is_not_a_date_source() -> None:
    assert source_of("local_nfo", _meta("ABC-003", release="2019-01-01")) is None


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (CostarGroupDecisionRequest, {"name": "甲", "action": "adopt"}),
        (CostarGroupDecisionRequest, {"name": "甲", "action": "adopt", "record_ids": []}),
        (FacetDedupBatchConfirmRequest, {}),
        (FacetDedupBatchConfirmRequest, {"items": []}),
    ],
)
def test_q403_batch_requests_must_name_what_the_user_saw(
    model: type[CostarGroupDecisionRequest] | type[FacetDedupBatchConfirmRequest], body: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(body)


def test_q576_series_threshold_is_a_setting() -> None:
    assert HotSettings().series_shelf.min_films == 2
    with pytest.raises(ValidationError):
        HotSettings.model_validate({"series_shelf": {"min_films": 0}})


def test_q258_offline_rescrapes_are_not_held_back_by_the_start_interval() -> None:
    excluded, filters = OfflineLane().claim_filters([], cap=8, waiting=True, exempt=[])
    assert TaskType.SCRAPE not in excluded and filters == {"skip_online_scrapes": True}
