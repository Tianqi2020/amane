"""duplicate_reviews: 候选 / 拦下 / 处理 / 列表."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import DuplicateResolution, DuplicateReviewStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _seed(repo: Repository, count: int = 2) -> tuple[int, list[int]]:
    meta = await repo.upsert_metadata("AIAV-001", title="标题")
    library = await repo.create_library(name="lib", path="/lib")
    assert meta.id is not None and library.id is not None
    ids: list[int] = []
    for index in range(count):
        media = await repo.create_media_file(library.id, path=f"/lib/{index}/AIAV-001.mp4", metadata_id=meta.id)
        assert media.id is not None
        ids.append(media.id)
    return meta.id, ids


@pytest.mark.asyncio(loop_scope="function")
async def test_hold_upserts_single_row_and_resets_resolution(repo: Repository) -> None:
    meta_id, (new, old) = await _seed(repo)
    first = await repo.hold_duplicate(new, old, meta_id, "/a", "/b")
    assert first.id is not None
    resolved = await repo.resolve_duplicate(first.id, DuplicateResolution.KEEP_BOTH, [old])
    assert resolved is not None
    assert (resolved.status, resolved.approved_other_ids) == (DuplicateReviewStatus.RESOLVED, [old])

    again = await repo.hold_duplicate(new, old, meta_id, "/a2", "/b2")
    assert again.id == first.id
    assert (again.status, again.resolution, again.approved_other_ids) == (DuplicateReviewStatus.PENDING, None, None)
    assert (again.path, again.other_path) == ("/a2", "/b2")
    _, total = await repo.list_duplicate_reviews()
    assert total == 1
    assert await repo.resolve_duplicate(999999, DuplicateResolution.REPLACE) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_candidates_exclude_self_and_pending(repo: Repository) -> None:
    meta_id, (a, b, c) = await _seed(repo, 3)
    other_meta = await repo.upsert_metadata("AIAV-002")
    assert other_meta.id is not None
    library = (await repo.list_libraries())[0]
    assert library.id is not None
    stranger = await repo.create_media_file(library.id, path="/lib/x/AIAV-002.mp4", metadata_id=other_meta.id)
    assert stranger.id is not None

    assert [m.id for m in await repo.list_duplicate_candidates(meta_id, a)] == [b, c]
    await repo.hold_duplicate(b, a, meta_id, "/b", "/a")
    assert [m.id for m in await repo.list_duplicate_candidates(meta_id, a)] == [c]
    review = await repo.get_duplicate_review_by_media(b)
    assert review is not None and review.id is not None
    await repo.resolve_duplicate(review.id, DuplicateResolution.KEEP_OLD)
    assert [m.id for m in await repo.list_duplicate_candidates(meta_id, a)] == [b, c]


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_files_keeps_review_and_list_shows_snapshots(repo: Repository) -> None:
    meta_id, (new, old) = await _seed(repo)
    review = await repo.hold_duplicate(new, old, meta_id, "/new", "/old")
    assert review.id is not None
    rows, total = await repo.list_duplicate_reviews(status=DuplicateReviewStatus.PENDING)
    assert total == 1
    assert (rows[0].number, rows[0].title) == ("AIAV-001", "标题")
    assert rows[0].media is not None and rows[0].media.id == new
    assert rows[0].other is not None and rows[0].other.id == old

    await repo.resolve_duplicate(review.id, DuplicateResolution.KEEP_OLD, path="/trash/new")
    assert await repo.delete_media_file(new)
    rows, total = await repo.list_duplicate_reviews(status=DuplicateReviewStatus.RESOLVED)
    assert total == 1 and rows[0].media is None
    assert rows[0].other is not None and rows[0].other.id == old
    assert (rows[0].review.path, rows[0].review.other_path) == ("/trash/new", "/old")

    assert await repo.delete_media_file(old)
    rows, _ = await repo.list_duplicate_reviews()
    assert rows[0].other is None and rows[0].review.other_path == "/old"


@pytest.mark.asyncio(loop_scope="function")
async def test_list_paginates_newest_first(repo: Repository) -> None:
    meta_id, ids = await _seed(repo, 4)
    await repo.hold_duplicate(ids[1], ids[0], meta_id, "/1", "/0")
    await repo.hold_duplicate(ids[2], ids[0], meta_id, "/2", "/0")
    await repo.hold_duplicate(ids[3], ids[0], meta_id, "/3", "/0")
    rows, total = await repo.list_duplicate_reviews(offset=1, limit=1)
    assert total == 3
    assert [r.review.path for r in rows] == ["/2"]


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_only_pending_keeps_user_resolution(repo: Repository) -> None:
    """(fork, Q380) 程序路径带 ``only_pending``: 用户已处理的审核不改成 ``SOURCE_CHANGED``."""
    meta_id, (new, old) = await _seed(repo)
    held = await repo.hold_duplicate(new, old, meta_id, "/a", "/b")
    assert held.id is not None
    chosen = await repo.resolve_duplicate(held.id, DuplicateResolution.KEEP_BOTH, [old])
    assert chosen is not None

    kept = await repo.resolve_duplicate(held.id, DuplicateResolution.SOURCE_CHANGED, only_pending=True)
    assert kept is not None and kept.resolution is DuplicateResolution.KEEP_BOTH
    stored = await repo.get_duplicate_review(held.id)
    assert stored is not None
    assert (stored.resolution, stored.approved_other_ids) == (DuplicateResolution.KEEP_BOTH, [old])
    assert stored.updated_at == chosen.updated_at

    again = await repo.hold_duplicate(new, old, meta_id, "/a", "/b")
    assert again.id is not None
    closed = await repo.resolve_duplicate(again.id, DuplicateResolution.SOURCE_CHANGED, only_pending=True)
    assert closed is not None and closed.resolution is DuplicateResolution.SOURCE_CHANGED
