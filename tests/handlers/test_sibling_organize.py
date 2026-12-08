"""同号两部片的整理: 默认模板下目标目录撞名时, 兄弟条目的文件改进「番号 (variant)」目录; 其余撞名照旧."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "ABC-123"


async def _library(repo: Repository, tmp_path: Path) -> tuple[int, Path]:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="lib", path=str(root), write_nfo=False, copy_resources=[])
    assert lib.id is not None
    return lib.id, root


async def _file(repo: Repository, lib_id: int, root: Path, meta_id: int, relative: str) -> tuple[int, Path]:
    video = root / relative
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib_id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media.id is not None
    return media.id, video


async def _organize(repo: Repository, store: ResourceStore, lib_id: int, *media_ids: int):
    config = HotSettings(nfo=NfoConfig(duplicate_check=False))
    handler = OrganizeHandler(repo, config, store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=list(media_ids)))
    assert result.success is True and result.result is not None
    return result.result


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_goes_to_number_variant_folder(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    main = await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2009")
    assert main.id is not None and other.id is not None
    first_id, _ = await _file(repo, lib_id, root, main.id, f"inbox/{NUMBER}.mp4")
    second_id, _ = await _file(repo, lib_id, root, other.id, f"inbox2/{NUMBER}.mp4")

    first = await _organize(repo, resource_store, lib_id, first_id)
    second = await _organize(repo, resource_store, lib_id, second_id)

    assert (first.organized, first.conflicted, second.organized, second.conflicted) == (1, 0, 1, 0)
    placed = [(await repo.get_media_file(i)) for i in (first_id, second_id)]
    paths = [Path(m.path).relative_to(root).as_posix() for m in placed if m is not None]
    # 文件夹加区分, 文件名不变.
    assert paths == [f"Unknown/{NUMBER}/{NUMBER}.mp4", f"Unknown/{NUMBER} (2009)/{NUMBER}.mp4"]


@pytest.mark.asyncio(loop_scope="function")
async def test_same_entry_conflict_stays_conflict(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    main = await repo.upsert_metadata(NUMBER)
    assert main.id is not None
    first_id, _ = await _file(repo, lib_id, root, main.id, f"inbox/{NUMBER}.mp4")
    second_id, second_video = await _file(repo, lib_id, root, main.id, f"inbox2/{NUMBER}.mp4")
    await _organize(repo, resource_store, lib_id, first_id)

    result = await _organize(repo, resource_store, lib_id, second_id)

    assert (result.organized, result.conflicted) == (0, 1)
    assert second_video.exists()
    assert not (root / "Unknown" / f"{NUMBER} (2009)").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_unrelated_occupant_stays_conflict(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """占用目标的文件不属于任何同号条目 (没有条目): 照旧冲突, 不改目录."""
    lib_id, root = await _library(repo, tmp_path)
    other = await repo.upsert_metadata(NUMBER, variant="2009")
    assert other.id is not None
    squatter = root / "Unknown" / NUMBER / f"{NUMBER}.mp4"
    squatter.parent.mkdir(parents=True)
    squatter.write_bytes(b"x")
    media_id, video = await _file(repo, lib_id, root, other.id, f"inbox/{NUMBER}.mp4")

    result = await _organize(repo, resource_store, lib_id, media_id)

    assert (result.organized, result.conflicted) == (0, 1)
    assert video.exists()
