"""series_folder_reviews: 拦下 / 处理 / 列表."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import SeriesFolderResolution, SeriesFolderReviewStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _seed(repo: Repository, number: str = "AIAV-001") -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, title="标题", series="新系列", raw={"dmm": {"series": "新系列"}})
    assert meta.id is not None
    library = await repo.create_library(name="lib", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=f"/lib-{number}/旧/{number}/{number}.mp4")
    assert media.id is not None
    return media.id, meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_hold_upserts_single_row_and_refreshes_snapshot(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    first = await repo.hold_series_folder(media_id, meta_id, "旧", "新系列", "片商", None)
    second = await repo.hold_series_folder(media_id, meta_id, "旧", "更新系列", "片商", "发行")
    assert first.id == second.id
    assert second.series == "更新系列"
    assert second.publisher == "发行"
    assert second.status is SeriesFolderReviewStatus.PENDING
    _, total = await repo.list_series_folder_reviews()
    assert total == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_then_hold_returns_to_pending(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    review = await repo.hold_series_folder(media_id, meta_id, "旧", "新系列", None, None)
    assert review.id is not None
    resolved = await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "新系列")
    assert resolved is not None
    assert resolved.status is SeriesFolderReviewStatus.RESOLVED
    assert resolved.resolution is SeriesFolderResolution.ACCEPT_NEW
    assert resolved.approved_series == "新系列"

    held = await repo.hold_series_folder(media_id, meta_id, "旧", "别的系列", None, None)
    assert held.status is SeriesFolderReviewStatus.PENDING
    assert held.resolution is None
    assert held.approved_series is None
    by_media = await repo.get_series_folder_review_by_media(media_id)
    assert by_media is not None and by_media.id == review.id


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_missing_returns_none(repo: Repository) -> None:
    assert await repo.resolve_series_folder(999, SeriesFolderResolution.KEEP_FOLDER) is None
    assert await repo.get_series_folder_review(999) is None
    assert await repo.get_series_folder_review_by_media(999) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_list_filters_by_status_and_pages(repo: Repository) -> None:
    a_media, a_meta = await _seed(repo, "AAA-001")
    b_media, b_meta = await _seed(repo, "BBB-002")
    await repo.hold_series_folder(a_media, a_meta, "旧", "新系列", None, None)
    b = await repo.hold_series_folder(b_media, b_meta, "旧", "新系列", None, None)
    assert b.id is not None
    await repo.resolve_series_folder(b.id, SeriesFolderResolution.KEEP_FOLDER)

    pending, total = await repo.list_series_folder_reviews(status=SeriesFolderReviewStatus.PENDING)
    assert total == 1
    assert pending[0].number == "AAA-001"
    assert pending[0].path.endswith("AAA-001.mp4")
    assert pending[0].raw == {"dmm": {"series": "新系列"}}
    resolved, total = await repo.list_series_folder_reviews(status=SeriesFolderReviewStatus.RESOLVED)
    assert total == 1 and resolved[0].number == "BBB-002"

    page, total = await repo.list_series_folder_reviews(offset=1, limit=1)
    assert total == 2 and len(page) == 1
    empty, total = await repo.list_series_folder_reviews(offset=5)
    assert total == 2 and empty == []


@pytest.mark.parametrize(
    ("folder", "held"),
    [("片商甲", True), ("别的系列", True), ("(自定义)我的收藏", False), ("（自定义）系列甲", False)],
)
def test_folder_check_compares_only_with_the_series(tmp_path: Path, folder: str, held: bool) -> None:
    """(fork, Q584 / 清单 R-95) 文件夹名和片商、发行商一样的不放行, 「(自定义)」开头的不比不拦."""
    from amane.db.models import Metadata
    from amane.handlers.series_folder import mismatched_folder

    meta = Metadata(number="ABC-001", series="系列乙", studio="片商甲", publisher="片商甲")
    video = tmp_path / folder / "ABC-001" / "ABC-001.mp4"
    assert mismatched_folder(video, meta, tmp_path) == (folder if held else None)
