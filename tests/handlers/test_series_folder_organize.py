"""ORGANIZE 的系列文件夹校验: 不一致时不整理并记待确认项."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFile, MediaFileStatus, SeriesFolderResolution, SeriesFolderReviewStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.observability.models import OrganizeConflictReason

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "AIAV-001"


def _settings(check: bool) -> HotSettings:
    return HotSettings(nfo=NfoConfig(series_folder_check=check))


async def _setup(
    repo: Repository,
    tmp_path: Path,
    folder: str = "旧系列",
    *,
    series: str | None = None,
    studio: str | None = None,
    publisher: str | None = None,
) -> tuple[int, int, int, Path]:
    """库根下建 ``folder/AIAV-001/AIAV-001.mp4``; 返回 (库, 条目, 文件, 视频)."""
    root = tmp_path / "lib"
    video = root / folder / NUMBER / f"{NUMBER}.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    metadata = await repo.upsert_metadata(number=NUMBER, series=series, studio=studio, publisher=publisher)
    assert lib.id is not None and metadata.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=metadata.id
    )
    assert media.id is not None
    return lib.id, metadata.id, media.id, video


async def _run(repo: Repository, store: ResourceStore, lib_id: int, media_id: int, check: bool = True):
    handler = OrganizeHandler(repo, _settings(check), store)
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
    assert result.success is True and result.result is not None
    return result.result


async def _media(repo: Repository, media_id: int) -> MediaFile:
    media = await repo.get_media_file(media_id)
    assert media is not None
    return media


@pytest.mark.asyncio(loop_scope="function")
async def test_switch_off_organizes_as_usual(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path, series="新系列", studio="片商")
    result = await _run(repo, resource_store, lib_id, media_id, check=False)
    assert result.organized == 1 and result.conflicted == 0
    assert not video.exists()
    assert (await _media(repo, media_id)).path != str(video)
    assert await repo.get_series_folder_review_by_media(media_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_mismatch_holds_file(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, _, media_id, video = await _setup(repo, tmp_path, series="新系列", studio="片商")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    assert [c.reason for c in result.conflicts] == [OrganizeConflictReason.series_mismatch]
    assert result.conflicts[0].path == str(video)
    assert video.exists()
    assert sorted(p.name for p in video.parent.iterdir()) == [video.name]
    assert (await _media(repo, media_id)).path == str(video)
    review = await repo.get_series_folder_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.folder_name, review.series) == (SeriesFolderReviewStatus.PENDING, "旧系列", "新系列")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("folder", "meta"),
    [
        ("片商X", {"studio": "片商X", "series": "别的系列"}),
        ("发行Y", {"publisher": "发行Y", "series": "别的系列"}),
        ("(自定义)合集", {"series": "别的系列"}),
        ("（自定义）合集", {"series": "别的系列"}),
        ("系列A", {"series": "系列A"}),
    ],
)
async def test_consistent_or_exempt_organizes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, folder: str, meta: dict[str, str | None]
) -> None:
    lib_id, _, media_id, _ = await _setup(
        repo,
        tmp_path,
        folder=folder,
        series=meta.get("series"),
        studio=meta.get("studio"),
        publisher=meta.get("publisher"),
    )
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert await repo.get_series_folder_review_by_media(media_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_fixed_series_releases_and_marks_source_changed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, meta_id, media_id, _ = await _setup(repo, tmp_path, series="新系列")
    assert (await _run(repo, resource_store, lib_id, media_id)).conflicted == 1
    await repo.update_metadata(meta_id, series="旧系列")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)
    review = await repo.get_series_folder_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (
        SeriesFolderReviewStatus.RESOLVED,
        SeriesFolderResolution.SOURCE_CHANGED,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_accept_new_passes_until_series_changes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path, series="新系列")
    assert (await _run(repo, resource_store, lib_id, media_id)).conflicted == 1
    review = await repo.get_series_folder_review_by_media(media_id)
    assert review is not None and review.id is not None
    await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "新系列")

    # 系列又被改成别的: 批准作废, 重新拦下.
    await repo.update_metadata(meta_id, series="另一个系列")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    assert video.exists()
    held = await repo.get_series_folder_review_by_media(media_id)
    assert held is not None
    assert (held.status, held.resolution, held.approved_series) == (SeriesFolderReviewStatus.PENDING, None, None)

    # 批准的系列值未变 (口径相同即可): 放行.
    await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "另一个　系列")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_not_series_layout_organizes(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """视频直接在库根下: 不校验."""
    root = tmp_path / "lib"
    root.mkdir()
    video = root / f"{NUMBER}.mp4"
    video.write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    meta = await repo.upsert_metadata(number=NUMBER, series="新系列")
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    result = await _run(repo, resource_store, lib.id, media.id)
    assert (result.organized, result.conflicted) == (1, 0)
