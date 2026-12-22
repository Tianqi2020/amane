"""(fork) 刮削 / 重算采用之后就把库内重复登记进重复审核 (不等整理时才发现): STSK-031 型, 同一部片在单集库与系列库各有一份、文件名没有分段标记."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import DuplicateResolution, DuplicateReviewStatus, MediaFileStatus
from amane.handlers.duplicates import register_duplicates
from amane.handlers.scrape import _register_library_duplicates
from amane.organize import duplicates as duplicates_module
from amane.parsing.nfo_files import is_nfo_backup
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository

NUMBER = "STSK-031"


@pytest.fixture(autouse=True)
def amane_nfo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", lambda path: not is_nfo_backup(path))


async def _library(repo: Repository, tmp_path: Path, name: str) -> tuple[int, Path]:
    root = tmp_path / name
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name=name, path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    return lib.id, root


async def _file(repo: Repository, lib_id: int, root: Path, meta_id: int, relative: str) -> int:
    video = root / relative
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib_id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media.id is not None
    return media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_two_copies_without_part_marker_are_registered_once(repo: Repository, tmp_path: Path) -> None:
    single_lib, single = await _library(repo, tmp_path, "single")
    series_lib, series = await _library(repo, tmp_path, "series")
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    first = await _file(repo, single_lib, single, meta.id, f"{NUMBER}/{NUMBER}.mp4")
    second = await _file(repo, series_lib, series, meta.id, f"某系列/{NUMBER}/{NUMBER}.mp4")

    held = await register_duplicates(repo, meta)

    assert held == [second]  # 同一批两份相同的只拦下较新的那份
    review = await repo.get_duplicate_review_by_media(second)
    assert review is not None and review.status is DuplicateReviewStatus.PENDING and review.other_media_file_id == first
    assert await repo.get_duplicate_review_by_media(first) is None
    # 再登记一次不重复建
    assert await register_duplicates(repo, meta) == [second]


@pytest.mark.asyncio(loop_scope="function")
async def test_single_copy_registers_nothing(repo: Repository, tmp_path: Path) -> None:
    lib, root = await _library(repo, tmp_path, "single")
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    await _file(repo, lib, root, meta.id, f"{NUMBER}/{NUMBER}.mp4")
    assert await register_duplicates(repo, meta) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_skips_the_disk_for_a_film_with_fewer_than_two_files(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刮削 / 采用写库后的登记: 只绑定一个文件 (或没有文件) 时不到磁盘上核对, 但留着的待确认项照样结案; 两个文件时照常登记."""
    from amane.handlers import duplicates as handler_module

    lib, root = await _library(repo, tmp_path, "single")
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    probed: list[Path] = []
    real = handler_module.existing_disk_path

    async def probe(path: Path) -> Path | None:
        probed.append(path)
        return await real(path)

    monkeypatch.setattr(handler_module, "existing_disk_path", probe)
    assert await _register_library_duplicates(repo, meta) == []

    first = await _file(repo, lib, root, meta.id, f"{NUMBER}/{NUMBER}.mp4")
    second = await _file(repo, lib, root, meta.id, f"另一份/{NUMBER}/{NUMBER}.mp4")
    assert await _register_library_duplicates(repo, meta) == [second] and probed
    probed.clear()

    await repo.delete_media_file(first)
    assert await _register_library_duplicates(repo, meta) == []
    review = await repo.get_duplicate_review_by_media(second)
    assert review is not None and review.status is DuplicateReviewStatus.RESOLVED
    assert review.resolution is DuplicateResolution.SOURCE_CHANGED
    assert probed == []
