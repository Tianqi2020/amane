"""落盘前确认的未决项汇总: 各类都能查出, 演员 / 片商类挡挂这个实体的全部影片, 已解决的不再出现."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    CostarRecord,
    CostarStatus,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    ImageReviewKind,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
    UnmaskRecord,
    UnresolvedKind,
)
from amane.db.repos import ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _film(repo: Repository, number: str, **fields) -> int:
    meta = await repo.upsert_metadata(number=number, **fields)
    assert meta.id is not None
    return meta.id


async def _kinds(repo: Repository, *ids: int) -> dict[int, set[UnresolvedKind]]:
    found = await repo.unresolved_items(ids)
    return {i: {item.kind for item in items} for i, items in found.items()}


async def _facet_review(repo: Repository, kind: FacetKind, names: list[str], **kw) -> int:
    async with repo._write_session() as session:
        row = FacetDedupReview(
            kind=kind,
            names=names,
            counts={},
            reason="r",
            source=kw.get("source", FacetDedupSource.LLM),
            status=kw.get("status", FacetDedupStatus.PENDING),
        )
        session.add(row)
        await session.commit()
        assert row.id is not None
        return row.id


async def test_clean_film_has_no_items(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"], studio="S1")
    assert await repo.unresolved_items([a]) == {}
    summary = await repo.unresolved_summary()
    assert (summary.blocked_films, summary.by_kind) == (0, {})


async def test_nfo_field_pending_and_resolved(repo: Repository) -> None:
    a = await _film(repo, "AAA-001")
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="a",
                online_value="b",
            ),
            NfoFieldReview(
                metadata_id=0, field=MetadataField.PLOT, status=NfoReviewStatus.MANUAL, nfo_value="a", online_value="b"
            ),
        ],
    )
    items = (await repo.unresolved_items([a]))[a]
    assert [(i.kind, i.subject) for i in items] == [(UnresolvedKind.NFO_FIELD, "title")]
    assert items[0].tab == "nfo" and items[0].ref_id is not None


async def test_unmask_costar_image(repo: Repository) -> None:
    a = await _film(repo, "AAA-001")
    b = await _film(repo, "AAA-002")
    async with repo._write_session() as session:
        session.add(UnmaskRecord(metadata_id=a, field=MetadataField.TITLE, original="痴●", restored="痴●", pending=1))
        session.add(UnmaskRecord(metadata_id=b, field=MetadataField.TITLE, original="x", restored="x", pending=0))
        session.add(CostarRecord(metadata_id=a, name="乙", status=CostarStatus.PENDING))
        session.add(CostarRecord(metadata_id=b, name="乙", status=CostarStatus.REVOKED))
        await session.commit()
    await repo.replace_image_reviews(
        b,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    found = await _kinds(repo, a, b)
    assert found == {a: {UnresolvedKind.UNMASK, UnresolvedKind.COSTAR}, b: {UnresolvedKind.IMAGE}}


async def test_actor_level_items_block_every_film_of_the_actor(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002", actors=["甲", "乙"])
    c = await _film(repo, "AAA-003", actors=["乙"])
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    assert await _kinds(repo, a, b, c) == {a: {UnresolvedKind.ACTOR_FIELD}, b: {UnresolvedKind.ACTOR_FIELD}}
    review = (await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING))[0]
    assert review.id is not None
    assert await repo.resolve_actor_field_review(review.id) is not None
    assert await _kinds(repo, a, b, c) == {}


async def test_facet_dedup_actor_and_studio_and_site_id(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"], studio="片商一")
    b = await _film(repo, "AAA-002", actors=["甲甲"], studio="片商 一")
    c = await _film(repo, "AAA-003", actors=["丙"], studio="其他")
    await _facet_review(repo, FacetKind.ACTOR, ["甲", "甲甲"])
    await _facet_review(repo, FacetKind.STUDIO, ["片商一", "片商 一"])
    await _facet_review(repo, FacetKind.ACTOR, ["丙", "丁"], source=FacetDedupSource.SITE_ID)
    # 不挡: 已驳回、标签
    await _facet_review(repo, FacetKind.ACTOR, ["其他人", "另一人"], status=FacetDedupStatus.REJECTED)
    await _facet_review(repo, FacetKind.TAG, ["x", "y"])
    assert await _kinds(repo, a, b, c) == {
        a: {UnresolvedKind.FACET_DEDUP},
        b: {UnresolvedKind.FACET_DEDUP},
        c: {UnresolvedKind.ACTOR_DUP},
    }
    blocked = await repo.blocked_metadata_by_kind()
    assert blocked[UnresolvedKind.FACET_DEDUP] == {a, b} and blocked[UnresolvedKind.ACTOR_DUP] == {c}


async def test_kinds_filter_and_summary_counts(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002")
    c = await _film(repo, "AAA-003")
    for number, meta_id in (("AAA-001", a), ("AAA-002", b), ("AAA-003", c)):
        await repo.create_media_file(
            await _lib(repo, number),
            path=f"/x/{number}.mp4",
            number=number,
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta_id,
        )
    await _facet_review(repo, FacetKind.ACTOR, ["甲", "甲甲"])
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="a",
                online_value="b",
            )
        ],
    )
    assert {i.kind for i in (await repo.unresolved_items([a], {UnresolvedKind.NFO_FIELD}))[a]} == {
        UnresolvedKind.NFO_FIELD
    }
    assert await repo.unresolved_items([a], set()) == {}
    summary = await repo.unresolved_summary()
    assert summary.blocked_films == 1 and summary.ready_films == 2
    assert summary.by_kind == {UnresolvedKind.NFO_FIELD: 1, UnresolvedKind.FACET_DEDUP: 1}
    assert (await repo.unresolved_summary({UnresolvedKind.COSTAR})).blocked_films == 0
    page, total = await repo.page_unresolved_metadata(None, offset=0, limit=10)
    assert (total, [row[1] for row in page]) == (1, ["AAA-001"])


async def _lib(repo: Repository, tag: str) -> int:
    lib = await repo.create_library(name=f"lib-{tag}", path=f"/lib-{tag}", write_nfo=False, copy_resources=[])
    assert lib.id is not None
    return lib.id


def test_config_literal_matches_enum_and_default_gates_everything() -> None:
    import typing

    from amane.config import NfoConfig
    from amane.config.manager import UnresolvedGateKind

    assert set(typing.get_args(UnresolvedGateKind.__value__)) == {k.value for k in UnresolvedKind}
    assert set(NfoConfig().gate_kinds) == {k.value for k in UnresolvedKind}
