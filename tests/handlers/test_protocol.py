"""结果载荷落库契约: `TaskResult.as_dict` 的输出必须能被 `tasks.result` 列的 json.dumps 直接写出.

结果模型的字段因此只允许 JSON 原生类型; 新增结果模型时下面的表要求补一条用例.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from amane.db.models import FacetKind
from amane.enums import NameKind
from amane.handlers import models as handler_models
from amane.handlers.models import (
    ActorDupMergeResult,
    ActorOverviewTranslateResult,
    ActorPushResult,
    ActorScrapeResult,
    CleanupResult,
    Cloud115ApplyResult,
    Cloud115ScanResult,
    CompilationSyncResult,
    DeleteResult,
    DiscardDataPackResult,
    DiscardMovieNfoResult,
    DiscardRestoreResult,
    DiscardResult,
    FacetDedupResult,
    FacetNamesChange,
    FacetNamesKindOutcome,
    FacetNamesSyncResult,
    FileMarksTaskResult,
    ForumSearchResult,
    GenreCanonicalizeResult,
    JavlibrarySyncResult,
    JavlibraryWantResult,
    LegacyCleanupResult,
    LineageBackfillResult,
    NameLocalizeKindCounts,
    NameLocalizeResult,
    NfoFieldSyncResult,
    NfoTagRepairResult,
    OrganizeResult,
    OutputsCheckResult,
    OutputsStaleCheckResult,
    PerformerFlagRecomputeResult,
    PerformerFlagSyncResult,
    PosterUpscaleResult,
    R18ImportResult,
    R18RollbackResult,
    RecomputeResult,
    RefreshResult,
    RescrapeResult,
    ReviewRejudgeResult,
    ScanInvalidResult,
    ScrapeResult,
    SemanticBenchmarkResult,
    SemanticIndexResult,
    SeriesRefreshResult,
    SourceGapScanResult,
    SourcesBackfillResult,
    SourcesPagesCheckResult,
    TagTranslateLeftoverResult,
    TagTranslationRepairResult,
    TestModeUndoResult,
    TranscodeReplaceResult,
    UndoReportItem,
    UpscaleResult,
    VideoInfoBackfillResult,
)
from amane.handlers.protocol import TaskResult
from amane.net.errors import FailureReason
from amane.observability.models import (
    OrganizeConflict,
    OrganizeConflictReason,
    SiteOutcomeKind,
    SiteOutcomeRecord,
)
from amane.reviews.rejudge.protocol import RejudgeKind

RESULT_CASES = [
    pytest.param(
        ScrapeResult(
            metadata_id=7,
            field_sources={"title": "dmm"},
            failed_sites=["jav321"],
            outcomes=[
                SiteOutcomeRecord(site="javdb", outcome=SiteOutcomeKind.OK),
                SiteOutcomeRecord(
                    site="jav321",
                    outcome=SiteOutcomeKind.FAILED,
                    reason=FailureReason.NOT_FOUND,
                    http_status=404,
                    detail="HTTP 404",
                ),
            ],
        ),
        id="scrape",
    ),
    pytest.param(
        ActorScrapeResult(
            actor_id=3,
            field_sources={"image": "wikipedia"},
            failed_sites=[],
            image_count=4,
            outcomes=[SiteOutcomeRecord(site="wikipedia", outcome=SiteOutcomeKind.OK)],
        ),
        id="actor_scrape",
    ),
    pytest.param(
        ActorPushResult(
            requested=3,
            matched=2,
            updated=1,
            images=1,
            skipped=1,
            not_found=1,
            no_image=1,
            missing=0,
            failed=0,
            failures=[],
        ),
        id="actor_push",
    ),
    pytest.param(
        OrganizeResult(
            organized=2,
            skipped=1,
            conflicted=1,
            failed=0,
            pruned_dirs=1,
            conflicts=[
                OrganizeConflict(
                    path="/lib/incoming/a.mp4", target="/lib/A/a.mp4", reason=OrganizeConflictReason.target_exists
                )
            ],
        ),
        id="organize",
    ),
    pytest.param(RefreshResult(added=2, removed=1, scrape=2), id="refresh"),
    pytest.param(CleanupResult(files_removed=1, resources_removed=0), id="cleanup"),
    pytest.param(UpscaleResult(scanned=3, upscaled=1, skipped=1, failed=1), id="upscale"),
    pytest.param(PosterUpscaleResult(candidates=3, upscaled=2, failed=1, placed=1), id="poster_upscale"),
    pytest.param(SemanticIndexResult(scanned=10, indexed=8, skipped=1, missing=1, failed=0), id="semantic_index"),
    pytest.param(R18ImportResult(imported=True, etag=None), id="r18_import"),
    pytest.param(R18RollbackResult(), id="r18_rollback"),  # (fork)
    pytest.param(RescrapeResult(submitted=5, metadata=3, actors=2), id="rescrape"),
    pytest.param(
        SeriesRefreshResult(resolved=1, unresolved=2, refreshed=3, failed=0, new_works=4), id="series_refresh"
    ),
    pytest.param(
        ScanInvalidResult(
            inventory_id="abc123",
            entries=4,
            dirs=1,
            scope_path="/lib/incoming",
            truncated=True,
            skipped_dirs=1,
            skipped_files=2,
            blocked_dirs=0,
        ),
        id="scan_invalid",
    ),
    pytest.param(
        DeleteResult(
            deleted=3,
            changed=1,
            failed=0,
            freed_bytes=1024,
            hardlink_items=2,
            pruned_dirs=1,
            excluded=1,
            indexed=4,
            reverify_rejected=1,
        ),
        id="delete",
    ),
    pytest.param(
        LegacyCleanupResult(films=2, moved=5, moved_bytes=2048, dirs_removed=1, skipped=1, batches=["b1"]),
        id="legacy_cleanup",
    ),
    pytest.param(
        DiscardResult(metadata_id=1, archives=["/up/lib/A/a.rar"], moved_files=2, bytes_moved=10, nfo="changed"),
        id="discard",
    ),
    pytest.param(
        DiscardRestoreResult(metadata_id=1, restored=["/lib/A/a.mp4"], cleared_only=False, nfo="unchanged"),
        id="discard_restore",
    ),
    pytest.param(
        DiscardMovieNfoResult(written=2, unchanged=1, skipped=1, skipped_busy=1, emby_nfo_folders=1),
        id="discard_movie_nfo",
    ),
    pytest.param(DiscardDataPackResult(written=2, already=1, skipped=1), id="discard_data_pack"),
    pytest.param(
        FacetDedupResult(kind=FacetKind.STUDIO, auto_merged=2, pending=1, skipped=0, llm_used=True),
        id="facet_dedup",
    ),
    pytest.param(NfoFieldSyncResult(patched=3, unchanged=1, not_found=2, reorganize_tasks=1), id="nfo_field_sync"),
    pytest.param(GenreCanonicalizeResult(films_changed=3, mapped=5, attr_dropped=2), id="genre_canonicalize"),
    pytest.param(
        FacetNamesSyncResult(
            studio=FacetNamesKindOutcome(
                rules_added=2, changes=[FacetNamesChange(old="マックスエー", new="Max A", films=3, action="rename")]
            )
        ),
        id="facet_names_sync",
    ),
    pytest.param(
        PerformerFlagSyncResult(av_somurie_posts=4, recompute_queued=True),
        id="performer_flag_sync",
    ),
    pytest.param(CompilationSyncResult(requests=3, works=40, kinds={"clips": 2}, links=7), id="compilation_sync"),
    pytest.param(
        PerformerFlagRecomputeResult(films={"suspected": 1}, films_judged=5, actors_judged=3),
        id="performer_flag_recompute",
    ),
    pytest.param(
        ReviewRejudgeResult(kind=RejudgeKind.IMAGE, counts={"withdraw": 2}, applied={"withdraw": 2}),
        id="review_rejudge",
    ),
    pytest.param(
        JavlibrarySyncResult(added=2, removed=1, failures={"http_500": 1}, wanted_added=3),
        id="javlibrary_sync",
    ),
    pytest.param(
        JavlibraryWantResult(due=3, added=2, preexisting=1, failures={"http_500": 1}),
        id="javlibrary_want",
    ),
    pytest.param(
        ForumSearchResult(numbers_total=3, searched=2, downloaded=1, links=4, found_numbers=["SSIS-001"]),
        id="forum_search",
    ),
    pytest.param(Cloud115ScanResult(scan_id=1, finished=True, dirs_listed=3, entries_seen=9), id="cloud115_scan"),
    pytest.param(
        Cloud115ApplyResult(batch=7, deleted=2, moved=1, renamed=1, dirs_created=3, problems=["/a.url: 不在了"]),
        id="cloud115_apply",
    ),
    pytest.param(TranscodeReplaceResult(total=2, replaced=1, problems=["ABC-123: 已经换过了"]), id="transcode_replace"),
    pytest.param(
        NameLocalizeResult(
            kinds={NameKind.ACTOR: NameLocalizeKindCounts(names=3, changed=2, machine_ok=1)},
            failures=["あ: empty"],
        ),
        id="name_localize",
    ),
    pytest.param(
        ActorDupMergeResult(actors_checked=9, strong=1, weak=1, merged_groups=1, merged_actors=1), id="actor_dup_merge"
    ),
    pytest.param(NfoTagRepairResult(films_changed=3, marks_removed=5, glued_split=2), id="nfo_tag_repair"),
    pytest.param(TagTranslationRepairResult(translations_deleted=3, tags_changed=2), id="tag_translation_repair"),
    pytest.param(TagTranslateLeftoverResult(candidates=2, translated=1, failed=1), id="tag_translate_leftover"),
    pytest.param(
        ActorOverviewTranslateResult(requested=3, translated=1, skipped=1, failed=1), id="actor_overview_translate"
    ),
    pytest.param(
        VideoInfoBackfillResult(total=10, skipped=2, probed=6, unreadable=2, duration_checked=5, duration_flagged=1),
        id="video_info_backfill",
    ),
    pytest.param(FileMarksTaskResult(media_file_id=3, trigger="t"), id="file_marks"),
    pytest.param(SourceGapScanResult(films=2, nosource={"trailer": 1}), id="source_gap_scan"),  # (fork)
    pytest.param(OutputsCheckResult(scanned=4, ok=1, missing=1, modified=1, replaced=1), id="outputs_check"),
    pytest.param(
        OutputsStaleCheckResult(checked=3, counts={"current": 2, "stale_values": 1}), id="outputs_stale_check"
    ),
    pytest.param(RecomputeResult(run_id="r", total=3, done=3, same=1, differs=1, needs_model=1), id="recompute"),
    pytest.param(
        SourcesBackfillResult(metadata_scanned=3, written=5, written_by_basis={"task": 5}), id="sources_backfill"
    ),
    pytest.param(
        SourcesPagesCheckResult(totals={"lost": 1}, by_site={"lost": {"dmm": 1}}, pages_without_store=False),
        id="sources_pages_check",
    ),
    pytest.param(LineageBackfillResult(group_sha_filled=2, translations_matched=3), id="lineage_backfill"),
    pytest.param(
        SemanticBenchmarkResult(
            backend="Core ML",
            model="SigLIP2 Base v1",
            images_per_second=63.5,
            query_ms=28.4,
            load_ms=512.0,
            samples=16,
            measured_at="2026-10-30T02:55:00+08:00",
        ),
        id="semantic_benchmark",
    ),
    pytest.param(
        TestModeUndoResult(
            undone=5,
            noop=1,
            skipped=1,
            failed=0,
            items=[UndoReportItem(path="/lib/a.mp4", status="skipped", reason="原位置已被占用")],
        ),
        id="test_mode_undo",
    ),
]


class NonNativeResult(BaseModel):
    """探针: 这些类型只有 JSON 模式能转成原生值, python 模式会原样交给 json.dumps 报 TypeError."""

    type: str = "probe"
    path: Path
    when: datetime
    tags: set[str]


@pytest.mark.parametrize("result", RESULT_CASES)
def test_as_dict_is_json_serializable(result: BaseModel) -> None:
    dumped = TaskResult(success=True, result=result).as_dict()

    assert dumped is not None
    assert type(dumped["type"]) is str  # 判别标签落库后是普通字符串, 不带枚举类型
    assert json.loads(json.dumps(dumped)) == dumped


def test_as_dict_converts_non_native_fields(tmp_path: Path) -> None:
    path = tmp_path / "a.mp4"
    dumped = TaskResult(
        success=True,
        result=NonNativeResult(path=path, when=datetime(2026, 1, 1, tzinfo=UTC), tags={"srt"}),
    ).as_dict()

    assert dumped == {
        "type": "probe",
        "path": str(path),  # 路径按当前平台的写法落库
        "when": "2026-01-01T00:00:00Z",
        "tags": ["srt"],
    }


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param({"files_removed": 1}, {"files_removed": 1}, id="dict"),
        pytest.param(None, None, id="none"),
    ],
)
def test_as_dict_passthrough(result: dict[str, int] | None, expected: dict[str, int] | None) -> None:
    assert TaskResult(success=True, result=result).as_dict() == expected


def test_every_result_model_has_a_case() -> None:
    declared = {
        obj.__name__
        for obj in vars(handler_models).values()
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__name__.endswith("Result")
    }
    covered = {type(case.values[0]).__name__ for case in RESULT_CASES}

    assert declared == covered


def test_handler_payload_models_do_not_forbid_extra_fields() -> None:
    from pydantic import BaseModel

    from amane.handlers import models as handler_models

    strict = [
        name
        for name, cls in vars(handler_models).items()
        if isinstance(cls, type)
        and issubclass(cls, BaseModel)
        and name.endswith("Payload")
        and cls.model_config.get("extra") == "forbid"
    ]
    assert strict == []
