"""封面待审 (``image_reviews``): 仓库层刷新 / 结案规则与迁移."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from amane.db.models import ImageReviewKind, ImageReviewResolution, ImageReviewStatus
from amane.db.repos import ImageAlreadyResolved, ImageFinding
from amane.handlers.cover_review import SELF_IDENTIFIED_NOTE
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


def _local_finding(local_path: str) -> ImageFinding:
    return ImageFinding(
        ImageReviewKind.LOCAL_DIFFERS,
        "r",
        [
            {"url": "http://a/1.jpg", "site": "s", "role": "primary"},
            {"url": local_path, "site": "", "role": "local"},
        ],
    )


@pytest.mark.asyncio
async def test_keep_local_survives_moving_the_local_image(repo: Repository) -> None:
    """整理搬家后本地图的路径变了, 重刮得到的发现指纹不变: 「保留本地图」不会被重开."""
    meta_id = await _film(repo)
    kind = ImageReviewKind.LOCAL_DIFFERS
    await repo.replace_image_reviews(meta_id, [_local_finding("/old/folder/fanart.jpg")], checked=[kind])
    rows, _ = await repo.page_image_reviews()
    review_id = rows[0].review.id
    assert review_id is not None
    await repo.settle_image_review(review_id, ImageReviewResolution.KEEP_LOCAL)
    assert await repo.replace_image_reviews(meta_id, [_local_finding("/new/folder/fanart.jpg")], checked=[kind]) == 0
    assert await _states(repo) == {kind: (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEEP_LOCAL)}
    assert await repo.keeps_local_image(meta_id)
    # 网络地址变了才重开
    other = ImageFinding(kind, "r", [{"url": "http://a/2.jpg", "role": "primary"}, {"url": "/x", "role": "local"}])
    assert await repo.replace_image_reviews(meta_id, [other], checked=[kind]) == 1


@pytest.mark.asyncio
async def test_claimed_review_still_blocks_until_finished(repo: Repository) -> None:
    """认领 (处理中) 到写完影片之间门槛仍挡片; 结案后放行; 重复认领抛 ImageAlreadyResolved; 重刮不动处理中的行."""
    meta_id = await _film(repo)
    await repo.replace_image_reviews(
        meta_id, [_finding(MISMATCH, "a", "b"), _finding(LOW, "a", "b")], checked=[MISMATCH, LOW]
    )
    rows, _ = await repo.page_image_reviews()
    review = next(r.review for r in rows if r.review.kind is MISMATCH)
    assert review.id is not None
    claimed = await repo.claim_image_review(review.id, "b")
    assert claimed is not None and claimed.status is ImageReviewStatus.PROCESSING
    with pytest.raises(ImageAlreadyResolved):
        await repo.claim_image_review(review.id, "b")
    with pytest.raises(ImageAlreadyResolved):
        await repo.settle_image_review(review.id, ImageReviewResolution.KEPT)
    items = (await repo.unresolved_items([meta_id]))[meta_id]
    assert {i.ref_id for i in items} >= {review.id}  # 处理中的还在挡
    # 这时重刮 (候选变了) 也不改处理中的行
    assert await repo.replace_image_reviews(meta_id, [_finding(MISMATCH, "a", "z")], checked=[MISMATCH]) == 0
    row = await repo.get_image_review(review.id)
    assert row is not None and row.status is ImageReviewStatus.PROCESSING
    await repo.finish_image_review(review.id)
    assert await repo.unresolved_items([meta_id]) == {}  # 同片另一条随之结案
    states = await _states(repo)
    assert states[MISMATCH] == (ImageReviewStatus.RESOLVED, ImageReviewResolution.CHOSEN)
    assert states[LOW] == (ImageReviewStatus.RESOLVED, ImageReviewResolution.SUPERSEDED)


@pytest.mark.asyncio
async def test_startup_recovery_reopens_reviews_left_processing(repo: Repository) -> None:
    """认领后进程退出 (处理中永远挡片、再点 409): 启动对账退回待审, 可以再次选图; 别的状态不动."""
    meta_id = await _film(repo)
    await repo.replace_image_reviews(
        meta_id, [_finding(MISMATCH, "a", "b"), _finding(LOW, "a", "b")], checked=[MISMATCH, LOW]
    )
    rows, _ = await repo.page_image_reviews()
    by_kind = {r.review.kind: r.review for r in rows}
    stuck, other = by_kind[MISMATCH], by_kind[LOW]
    assert stuck.id is not None and other.id is not None
    await repo.claim_image_review(stuck.id, "b")
    assert await repo.recover_processing_image_reviews() == 1
    row = await repo.get_image_review(stuck.id)
    assert row is not None and row.status is ImageReviewStatus.PENDING and row.chosen_url is None
    untouched = await repo.get_image_review(other.id)
    assert untouched is not None and untouched.status is ImageReviewStatus.PENDING
    again = await repo.claim_image_review(stuck.id, "b")
    assert again is not None and again.status is ImageReviewStatus.PROCESSING
    await repo.finish_image_review(stuck.id)
    assert await repo.recover_processing_image_reviews() == 0


@pytest.mark.asyncio
async def test_reopen_only_restores_the_batch_closed_with_it(repo: Repository) -> None:
    """退回只动这次一起结案的行, 历史上别的 SUPERSEDED 行不动."""
    a = await _film(repo)
    await repo.replace_image_reviews(
        a,
        [_finding(MISMATCH, "a", "b"), _finding(LOW, "a", "b"), _local_finding("/x")],
        checked=[MISMATCH, LOW, ImageReviewKind.LOCAL_DIFFERS],
    )
    rows, _ = await repo.page_image_reviews()
    by_kind = {r.review.kind: r.review for r in rows}
    old = by_kind[ImageReviewKind.LOCAL_DIFFERS]
    assert old.id is not None
    # 历史: 这条早先被别的选图 (id 999) 一起结案
    async with repo._write_session() as session:
        row = await session.get(type(old), old.id)
        assert row is not None
        row.status = ImageReviewStatus.RESOLVED
        row.resolution = ImageReviewResolution.SUPERSEDED
        row.superseded_by = 999
        session.add(row)
        await session.commit()
    chosen = by_kind[MISMATCH]
    assert chosen.id is not None
    await repo.claim_image_review(chosen.id, "b")
    await repo.finish_image_review(chosen.id)
    await repo.reopen_image_review(chosen.id)
    states = await _states(repo)
    assert states[MISMATCH][0] is ImageReviewStatus.PENDING and states[LOW][0] is ImageReviewStatus.PENDING
    assert states[ImageReviewKind.LOCAL_DIFFERS] == (ImageReviewStatus.RESOLVED, ImageReviewResolution.SUPERSEDED)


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
        assert {"note", "superseded_by"} <= set(columns)
        gate = {c["name"] for c in inspect(conn).get_columns("organize_gate_overrides")}
        assert {"metadata_id", "snapshot", "note", "created_at"} <= gate
        assert {"fingerprint", "resolution", "resolved_at"} <= {
            c["name"] for c in inspect(conn).get_columns("actor_field_reviews")
        }
    command.downgrade(alembic_cfg, "c7a3e5b19d40")
    with engine.connect() as conn:
        assert "image_reviews" not in inspect(conn).get_table_names()
        assert "organize_gate_overrides" not in inspect(conn).get_table_names()
        assert "resolution" not in {c["name"] for c in inspect(conn).get_columns("actor_field_reviews")}


def _duga_finding(primary: str = "a", *, unverified: bool = True) -> ImageFinding:
    duga, own = "https://pic.duga.jp/unsecure/x/jacket.jpg", "https://pics.dmm.co.jp/mono/movie/abc001/abc001pl.jpg"
    first, second = (duga, own) if primary == "a" else (own, duga)
    candidates = [{"url": first, "role": "primary"}, {"url": second, "role": "other"}]
    if unverified and first == duga:
        candidates[0]["unverified"] = True
    return ImageFinding(ImageReviewKind.LOCAL_DIFFERS, "差别很大", candidates)


@pytest.mark.parametrize("prefix", ["", "重审撤回: "])
@pytest.mark.asyncio
async def test_a_film_judged_as_its_own_product_image_is_not_reopened(repo: Repository, prefix: str) -> None:
    """(fork, Q550) 按「主选就是本片商品图」结案后, 同样的候选重刮不重开; 主选换了才重开."""
    meta = await repo.upsert_metadata(number="ABC-001", title="t")
    assert meta.id is not None
    kind = ImageReviewKind.LOCAL_DIFFERS
    await repo.replace_image_reviews(meta.id, [_duga_finding()], checked=[kind])
    await repo.replace_image_reviews(meta.id, [], checked=[kind], notes={kind: prefix + SELF_IDENTIFIED_NOTE})

    assert await repo.replace_image_reviews(meta.id, [_duga_finding()], checked=[kind]) == 0
    assert await repo.replace_image_reviews(meta.id, [_duga_finding("b")], checked=[kind]) == 1


@pytest.mark.asyncio
async def test_a_review_cleared_for_another_reason_is_reopened(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-001", title="t")
    assert meta.id is not None
    kind = ImageReviewKind.LOCAL_DIFFERS
    await repo.replace_image_reviews(meta.id, [_duga_finding()], checked=[kind])
    await repo.replace_image_reviews(meta.id, [], checked=[kind], notes={kind: "「保留已有图片」已开启"})

    assert await repo.replace_image_reviews(meta.id, [_duga_finding()], checked=[kind]) == 1
