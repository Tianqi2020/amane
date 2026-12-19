"""字段级比对记录按演员库别名认人 (台账 Q172: FSDSS-721 蜜美杏 = 藤井蘭々)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.disagreement import find_field_disagreements
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import name_lists_share_person
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict
from amane.enums import MetadataField
from amane.handlers.identity import update_identity

if TYPE_CHECKING:
    from amane.db.repository import Repository


def test_shared_helper_used_by_name_lists() -> None:
    identity = {"a": ActorEntity(ids=frozenset({1})), "b": ActorEntity(ids=frozenset({1}))}
    assert name_lists_share_person(["a"], ["b"], identity)
    assert not name_lists_share_person(["a"], ["b"])
    assert not name_lists_share_person([], ["b"], identity)


def test_field_disagreement_uses_the_same_identity() -> None:
    """Q30: 取值站与另两站写的是同一个演员实体的不同名字, 不记「多数站不一致」."""
    result = AggregatedMetadata(number="X-1", field_sources={MetadataField.ACTORS: "dmm"})
    nodes = [("dmm", "dmm"), ("javbus", "javbus"), ("javdb", "javdb")]
    usable = {
        "dmm": MediaMetadata(number="X-1", actors=[FilmActor(name="藤井蘭々")]),
        "javbus": MediaMetadata(number="X-1", actors=[FilmActor(name="蜜美杏")]),
        "javdb": MediaMetadata(number="X-1", actors=[FilmActor(name="蜜美杏")]),
    }
    assert [d["field"] for d in find_field_disagreements(result, nodes, usable)] == ["actors"]
    identity = {"蜜美杏": ActorEntity(ids=frozenset({7})), "藤井蘭々": ActorEntity(ids=frozenset({7}))}
    assert find_field_disagreements(result, nodes, usable, identity) == []


# --- 旧 NFO 的身份待审在重算时按新规则清掉 ---


@pytest.mark.asyncio
async def test_update_identity_closes_pending_as_rechecked_with_prior_finding(repo: Repository) -> None:
    """(A1) 旧 NFO 不再触发身份待审: 重算时没有站级存疑, 旧 NFO 类的待审结案为 RECHECKED, 旧结论进 prior_findings."""
    meta = await repo.upsert_metadata("FSDSS-721", title="标题")
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None and meta.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/FSDSS-721.mp4")
    assert media.id is not None
    await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="理由",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["蜜美杏"], "online": ["藤井蘭々"]}],
    )

    await update_identity(repo, media.id, meta.id, site_finding=None, unverified_sites=[])

    review = await repo.get_identity_review_by_media(media.id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)
    assert review.prior_findings is not None and len(review.prior_findings) == 1
