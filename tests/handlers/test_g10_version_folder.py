"""(fork) 版本提示与整理前记版本: 用同一个版本判定的结果 (A-37).

判定结果带 ``folder`` (文件夹定的版本) 时, 与文件名并存破解和流出的 ``version`` 是破解; 这里用替身给出这种结果.
"""

from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings
from amane.db.models import MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore
from amane.organize.duplicates import DuplicateVersion, FileVersion, VersionSource
from amane.parsing import Mosaic, version_folders
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.net.http import WebClient

pytestmark = pytest.mark.asyncio(loop_scope="function")

file_module = import_module("amane.handlers.file")
preflight_module = import_module("amane.handlers.organize_preflight")


@dataclass(frozen=True)
class _Combined(FileVersion):
    folder: DuplicateVersion | None = None


def _combined(*_args: object, **_kwargs: object) -> FileVersion:
    """文件夹定流出、文件名写破解: 判定是破解, 文件名一侧与文件夹不符."""
    return _Combined(
        DuplicateVersion.CRACKED,
        VersionSource.FOLDER,
        conflict=DuplicateVersion.CRACKED,
        folder=DuplicateVersion.LEAKED,
    )


async def _setup(repo: Repository, root: Path) -> tuple[int, int]:
    root.mkdir(exist_ok=True)
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    version_folders.register_version_folders([(str(root / "v"), "leaked")])
    video = root / "v" / "AIAV-001.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")
    meta = await repo.upsert_metadata(number="AIAV-001")
    assert meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(video), number="AIAV-001", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    return lib.id, media.id


async def test_preflight_names_the_folder_version(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(version_folders, "_folders", ())
    await _setup(repo, tmp_path / "lib")
    monkeypatch.setattr(preflight_module, "file_version", _combined)
    hits = await preflight_module.organize_preflight(repo, HotSettings())
    assert [(h.version, h.name_version) for h in hits] == [("leaked", "cracked")]


async def test_organize_conflict_names_the_folder_version(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(version_folders, "_folders", ())
    lib_id, media_id = await _setup(repo, tmp_path / "lib")
    monkeypatch.setattr(file_module, "file_version", _combined)
    handler = OrganizeHandler(repo, HotSettings(), resource_store, cast("WebClient", None))
    ran = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
    assert ran.result is not None
    assert [c.detail for c in ran.result.conflicts] == ["片源文件夹定的是流出, 文件名写的是破解"]


async def test_recorded_mark_follows_the_version_judgement(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整理前记进库的版本与判定的一致, 不另按文件夹的设置记 (移出文件夹后仍是破解)."""
    monkeypatch.setattr(version_folders, "_folders", ())
    _, media_id = await _setup(repo, tmp_path / "lib")
    monkeypatch.setattr(file_module, "file_version", _combined)
    media = await repo.get_media_file(media_id)
    assert media is not None
    await file_module.record_nfo_version_as_mosaic(repo, media, None)
    stored = await repo.get_media_file(media_id)
    assert stored is not None and stored.mosaic is Mosaic.CRACKED
