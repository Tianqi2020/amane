"""(fork, Q627) 程序把处理过的审核结论改回待审前记进修改记录; 改名压掉的别名规则随放回一起回来."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.series_facets import WorkFormat, WorkSource
from amane.db.models import (
    RULE_REASON_PREFIX,
    RULE_REVIEW_MALE,
    FacetKind,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    MetadataField,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    SeriesCatalog,
    SeriesCatalogWork,
    SeriesFolderResolution,
    SeriesFolderReviewStatus,
    SeriesKindSource,
    SeriesWorkKind,
)
from amane.db.repos.facet_helpers import _upsert_alias, _upsert_block
from amane.db.repos.image_reviews import ImageFinding

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _restore_last(repo: Repository, kind: str) -> None:
    records, _ = await repo.list_undo_records(kind=kind, limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


async def test_reheld_series_folder_conclusion_can_be_restored(repo: Repository, tmp_path: Path) -> None:
    library = await repo.create_library(name="lib", path=str(tmp_path))
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=str(tmp_path / "AB-1.mp4"))
    meta = await repo.upsert_metadata(number="AB-1")
    assert media.id is not None and meta.id is not None
    review = await repo.hold_series_folder(media.id, meta.id, "甲", "乙", None, None)
    assert review.id is not None
    await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "乙")
    await repo.hold_series_folder(media.id, meta.id, "甲", "丙", None, None)

    await _restore_last(repo, "review_reopened")

    got = await repo.get_series_folder_review(review.id)
    assert got is not None
    assert (got.status, got.resolution, got.approved_series) == (
        SeriesFolderReviewStatus.RESOLVED,
        SeriesFolderResolution.ACCEPT_NEW,
        "乙",
    )


async def test_reopened_image_conclusion_can_be_restored(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="AB-2")
    assert meta.id is not None
    kind = ImageReviewKind.LOW_RESOLUTION
    await repo.replace_image_reviews(meta.id, [ImageFinding(kind, "r", [{"url": "a"}])], checked={kind})
    row = (await repo.pending_image_reviews(meta.id))[0]
    assert row.id is not None
    await repo.settle_image_review(row.id, ImageReviewResolution.KEPT)
    await repo.replace_image_reviews(meta.id, [ImageFinding(kind, "r", [{"url": "b"}])], checked={kind})

    await _restore_last(repo, "review_reopened")

    got = await repo.get_image_review(row.id)
    assert got is not None
    assert (got.status, got.resolution) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEPT)


async def test_actor_field_conclusion_merged_back_to_pending_can_be_restored(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="AB-3")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=meta.id,
                field=MetadataField.ACTORS,
                status=NfoReviewStatus.LLM,
                choice=NfoReviewChoice.ONLINE,
                confidence=0.9,
                reason="大模型定",
            )
        ],
    )
    male = NfoFieldReview(
        metadata_id=meta.id,
        field=MetadataField.ACTORS,
        status=NfoReviewStatus.PENDING,
        reason=f"{RULE_REASON_PREFIX} {RULE_REVIEW_MALE} 有男演员",
    )
    await repo.sync_rule_reviews(meta.id, [male], managed={MetadataField.ACTORS})

    await _restore_last(repo, "review_reopened")

    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    got = rows[0].review
    assert (got.status, got.choice, got.confidence) == (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE, 0.9)


async def test_rename_to_blocked_name_restores_inbound_alias_rule(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="AB-4", tags=["旧名", "留"])
    assert meta.id is not None
    items, _ = await repo.list_facets(FacetKind.TAG)
    tag_id = next(item.id for item in items if item.name == "旧名")
    async with repo._write_session() as session:
        await _upsert_alias(session, FacetKind.TAG, "更旧", "旧名")
        await _upsert_block(session, FacetKind.TAG, "屏蔽")
        await session.commit()
    before = {(r.source_name, str(r.action), r.target_name) for r in await repo.list_facet_rules(FacetKind.TAG)}

    await repo.rename_facet(FacetKind.TAG, tag_id, "屏蔽")
    await _restore_last(repo, "facet_rename")

    after = {(r.source_name, str(r.action), r.target_name) for r in await repo.list_facet_rules(FacetKind.TAG)}
    assert after == before


async def test_series_catalog_user_choices_can_be_restored(repo: Repository) -> None:
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id="1", name="甲", shown_sources=["dmm"], shown_formats=["flat"])
        session.add(catalog)
        await session.flush()
        assert catalog.id is not None
        work = SeriesCatalogWork(catalog_id=catalog.id, number="AB-9", content_id="ab9", title="t", is_new=True)
        session.add(work)
        await session.commit()
        catalog_id, work_id = catalog.id, work.id
    assert work_id is not None
    await repo.set_series_work_kind(work_id, SeriesWorkKind.COMPILATION)
    await repo.set_series_work_kind(work_id, None)
    await _restore_last(repo, "series_work_kind")
    await repo.set_series_catalog_sources(catalog_id, [WorkSource.MGSTAGE])
    await _restore_last(repo, "series_choice")
    await repo.set_series_catalog_formats(catalog_id, [WorkFormat.VR])
    await _restore_last(repo, "series_choice")
    await repo.mark_series_works_seen(work_ids=[work_id])
    await _restore_last(repo, "series_seen")

    async with repo._session() as session:
        catalog = await session.get(SeriesCatalog, catalog_id)
        work = await session.get(SeriesCatalogWork, work_id)
        assert catalog is not None and work is not None
        assert (catalog.shown_sources, catalog.shown_formats) == (["dmm"], ["flat"])
        assert (work.kind, work.kind_source, work.is_new) == (SeriesWorkKind.COMPILATION, SeriesKindSource.MANUAL, True)
