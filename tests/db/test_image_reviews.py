"""封面待审 (``image_reviews``): 仓库层刷新 / 结案规则与迁移."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from amane.db.models import ImageReviewKind, ImageReviewResolution, ImageReviewStatus
from amane.db.repos import ImageFinding
from tests.helpers import alembic_config

if TYPE_CHECKING:
    from amane.db.repository import Repository

LOW = ImageReviewKind.LOW_RESOLUTION
MISMATCH = ImageReviewKind.COVER_MISMATCH


def _finding(kind: ImageReviewKind, *urls: str) -> ImageFinding:
    return ImageFinding(kind, "r", [{"url": u, "site": "s", "role": "primary"} for u in urls])


async def _film(repo: Repository) -> int:
    meta = await repo.upsert_metadata(number="IMG-001")
    assert meta.id is not None
    return meta.id


async def _states(repo: Repository) -> dict[ImageReviewKind, tuple[ImageReviewStatus, ImageReviewResolution | None]]:
    rows, _ = await repo.page_image_reviews()
    return {row.review.kind: (row.review.status, row.review.resolution) for row in rows}


@pytest.mark.asyncio
async def test_findings_are_recorded_and_cleared_when_gone(repo: Repository) -> None:
    meta_id = await _film(repo)
    assert await repo.replace_image_reviews(meta_id, [_finding(LOW, "a")], checked=[LOW, MISMATCH]) == 1
    assert await _states(repo) == {LOW: (ImageReviewStatus.PENDING, None)}
    # 重刮不再有问题: 自动结案; 没检查的类别不动.
    await repo.replace_image_reviews(meta_id, [_finding(MISMATCH, "a", "b")], checked=[MISMATCH])
    assert (await _states(repo))[LOW] == (ImageReviewStatus.PENDING, None)
    await repo.replace_image_reviews(meta_id, [], checked=[LOW, MISMATCH])
    assert await _states(repo) == {
        LOW: (ImageReviewStatus.RESOLVED, ImageReviewResolution.CLEARED),
        MISMATCH: (ImageReviewStatus.RESOLVED, ImageReviewResolution.CLEARED),
    }


@pytest.mark.asyncio
async def test_user_decision_survives_rescrape_unless_candidates_change(repo: Repository) -> None:
    meta_id = await _film(repo)
    await repo.replace_image_reviews(meta_id, [_finding(MISMATCH, "a", "b")], checked=[MISMATCH])
    rows, _ = await repo.page_image_reviews()
    review_id = rows[0].review.id
    assert review_id is not None
    await repo.settle_image_review(review_id, ImageReviewResolution.KEPT)
    # 同一批候选再发现: 保持结案.
    assert await repo.replace_image_reviews(meta_id, [_finding(MISMATCH, "b", "a")], checked=[MISMATCH]) == 0
    assert await _states(repo) == {MISMATCH: (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEPT)}
    # 候选变了: 重开.
    assert await repo.replace_image_reviews(meta_id, [_finding(MISMATCH, "a", "c")], checked=[MISMATCH]) == 1
    assert await _states(repo) == {MISMATCH: (ImageReviewStatus.PENDING, None)}


@pytest.fixture
def alembic_cfg(tmp_path: Path):
    return alembic_config(tmp_path / "migrate.db")


def test_migration_creates_table_and_downgrades(alembic_cfg) -> None:
    command.upgrade(alembic_cfg, "a5e18c3d7b92")
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("image_reviews")}
        assert {"metadata_id", "kind", "status", "resolution", "candidates", "fingerprint", "chosen_url"} <= set(
            columns
        )
        assert columns["candidates"]["nullable"] is False
        uniques = inspect(conn).get_unique_constraints("image_reviews")
        assert [u["name"] for u in uniques] == ["uq_image_reviews_metadata_kind"]
        assert {"fingerprint", "resolution", "resolved_at"} <= {
            c["name"] for c in inspect(conn).get_columns("actor_field_reviews")
        }
    command.downgrade(alembic_cfg, "c7a3e5b19d40")
    with engine.connect() as conn:
        assert "image_reviews" not in inspect(conn).get_table_names()
        assert "resolution" not in {c["name"] for c in inspect(conn).get_columns("actor_field_reviews")}
