"""ORGANIZE 的系列文件夹校验: 不一致时不整理并记待确认项."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFile, MediaFileStatus, SeriesFolderResolution, SeriesFolderReviewStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore
from amane.observability.models import OrganizeConflictReason
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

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
    write_nfo: bool = False,
    poster_urls: list[str] | None = None,
) -> tuple[int, int, int, Path]:
    """库根下建 ``folder/AIAV-001/AIAV-001.mp4``; 返回 (库, 条目, 文件, 视频)."""
    root = tmp_path / "lib"
    video = root / folder / NUMBER / f"{NUMBER}.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(root), write_nfo=write_nfo)
    metadata = await repo.upsert_metadata(
        number=NUMBER, series=series, studio=studio, publisher=publisher, poster_urls=poster_urls or []
    )
    assert lib.id is not None and metadata.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=metadata.id
    )
    assert media.id is not None
    return lib.id, metadata.id, media.id, video


async def _poster_url(store: ResourceStore) -> str:
    """造一张能从资源库取到的海报, 返回它的内部 URL."""

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (379, 538), "red").save(dest)
        return True

    crop = await store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
    assert crop is not None
    return f"/api/resources/{ResourceStore.url_hash(crop.url)}"


class _ImageClient:
    """download 写出一张纯色图."""

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (379, 538), "blue").save(dest)
        return True


async def _run(repo: Repository, store: ResourceStore, lib_id: int, media_id: int, check: bool = True):
    handler = OrganizeHandler(repo, _settings(check), store, cast("WebClient", _ImageClient()))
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
    poster = await _poster_url(resource_store)
    lib_id, _, media_id, video = await _setup(
        repo, tmp_path, series="新系列", studio="片商", write_nfo=True, poster_urls=[poster]
    )
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    assert [c.reason for c in result.conflicts] == [OrganizeConflictReason.series_mismatch]
    assert result.conflicts[0].path == str(video)
    assert video.exists()
    # 不写 NFO, 不放图片, 视频原地.
    assert sorted(p.name for p in video.parent.iterdir()) == [video.name]
    assert sorted(p.name for p in video.parent.parent.iterdir()) == [NUMBER]
    assert (await _media(repo, media_id)).path == str(video)
    review = await repo.get_series_folder_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.folder_name, review.series) == (SeriesFolderReviewStatus.PENDING, "旧系列", "新系列")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("folder", "meta"),
    [
        ("系列A", {"series": "系列A"}),
    ],
)
async def test_consistent_organizes(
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
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(root), write_nfo=False)
    meta = await repo.upsert_metadata(number=NUMBER, series="新系列")
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    result = await _run(repo, resource_store, lib.id, media.id)
    assert (result.organized, result.conflicted) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("folder", "studio"),
    [("Unknown", None), ("unknown", None), ("Unknown", "S1")],
)
async def test_empty_series_passes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, folder: str, studio: str | None
) -> None:
    """系列为空: 只有模板回退值 Unknown 算一致 (清单 R-95: 和制作商一样的不放行)."""
    lib_id, _, media_id, _ = await _setup(repo, tmp_path, folder=folder, studio=studio)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_series_accept_new_flow(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """系列为空且制作商对不上: 拦下; 批准的是制作商, 它再变就重新拦下."""
    lib_id, meta_id, media_id, video = await _setup(repo, tmp_path, folder="S1", studio="S2")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    review = await repo.get_series_folder_review_by_media(media_id)
    assert review is not None and review.id is not None
    await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "S2")

    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert not video.exists()

    # 整理后文件已不在原处; 把它放回原处再变制作商.
    media = await _media(repo, media_id)
    moved = Path(media.path)
    video.parent.mkdir(parents=True, exist_ok=True)
    moved.replace(video)
    await repo.update_media_file(media_id, path=str(video))
    await repo.update_metadata(meta_id, studio="S3")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)
    held = await repo.get_series_folder_review_by_media(media_id)
    assert held is not None and held.status is SeriesFolderReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("folder", "meta"),
    [
        ("片商X", {"studio": "片商X", "series": "别的系列"}),
        ("发行Y", {"publisher": "发行Y", "series": "别的系列"}),
    ],
)
async def test_maker_names_are_held(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, folder: str, meta: dict[str, str]
) -> None:
    """(fork, Q584 / 清单 R-95) 只和系列字段比."""
    lib_id, _, media_id, _ = await _setup(
        repo,
        tmp_path,
        folder=folder,
        series=meta.get("series"),
        studio=meta.get("studio"),
        publisher=meta.get("publisher"),
    )
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (0, 1)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("folder", "series"), [("(自定义)合集", "别的系列"), ("（自定义）合集", None)])
async def test_custom_folder_is_not_compared_and_films_follow_their_series(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, folder: str, series: str | None
) -> None:
    """(fork, 清单 R-95) 「(自定义)」文件夹不比不拦; 里面的片照自己的系列字段整理, 没有系列的按单集片 (模板不带系列)."""
    lib_id, _, media_id, video = await _setup(repo, tmp_path, folder=folder, series=series)
    if series:
        await repo.update_library(lib_id, video_template="{series}/{number}/{number}.{ext}")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted, result.failed) == (1, 0, 0)
    moved = Path((await _media(repo, media_id)).path)
    root = tmp_path / "lib"
    assert moved.parent == (root / series / NUMBER if series else root / NUMBER)
    assert not video.exists()
    assert await repo.get_series_folder_review_by_media(media_id) is None
