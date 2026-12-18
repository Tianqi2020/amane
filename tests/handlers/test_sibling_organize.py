"""同号两部片的整理: 默认模板下目标目录撞名时, 兄弟条目的文件改进「番号 (variant)」目录; 其余撞名照旧."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.media import ResourceStore
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "ABC-123"


async def _library(repo: Repository, tmp_path: Path) -> tuple[int, Path]:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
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
    assert paths == [f"{NUMBER}/{NUMBER}.mp4", f"{NUMBER} (2009)/{NUMBER}.mp4"]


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
    assert not (root / f"{NUMBER} (2009)").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_unrelated_occupant_stays_conflict(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """占用目标的文件不属于任何同号条目 (没有条目): 照旧冲突, 不改目录."""
    lib_id, root = await _library(repo, tmp_path)
    other = await repo.upsert_metadata(NUMBER, variant="2009")
    assert other.id is not None
    squatter = root / NUMBER / f"{NUMBER}.mp4"
    squatter.parent.mkdir(parents=True)
    squatter.write_bytes(b"x")
    media_id, video = await _file(repo, lib_id, root, other.id, f"inbox/{NUMBER}.mp4")

    result = await _organize(repo, resource_store, lib_id, media_id)

    assert (result.organized, result.conflicted) == (0, 1)
    assert video.exists()


async def _two_files(
    repo: Repository,
    store: ResourceStore,
    tmp_path: Path,
    *,
    main_release: str | None,
    other_variant: str,
    other_release: str | None,
) -> list[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    lib_id, root = await _library(repo, tmp_path)
    main = await repo.upsert_metadata(NUMBER, release=main_release)
    other = await repo.upsert_metadata(NUMBER, variant=other_variant, release=other_release)
    assert main.id is not None and other.id is not None
    first_id, _ = await _file(repo, lib_id, root, main.id, f"inbox/{NUMBER}.mp4")
    second_id, _ = await _file(repo, lib_id, root, other.id, f"inbox2/{NUMBER}.mp4")
    await _organize(repo, store, lib_id, first_id)
    result = await _organize(repo, store, lib_id, second_id)
    assert (result.organized, result.conflicted) == (1, 0)
    placed = await repo.get_media_file(second_id)
    assert placed is not None
    return [Path(placed.path).relative_to(root).parent.name, Path(placed.path).name]


@pytest.mark.asyncio(loop_scope="function")
async def test_serial_variant_uses_release_year_for_folder(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    folder, name = await _two_files(
        repo, resource_store, tmp_path, main_release="2015-01-01", other_variant="2", other_release="2012-04-04"
    )
    assert (folder, name) == (f"{NUMBER} (2012)", f"{NUMBER}.mp4")


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_falls_back_to_serial_when_year_taken_or_missing(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    taken, _ = await _two_files(
        repo, resource_store, tmp_path / "a", main_release="2015-01-01", other_variant="2", other_release="2015-06-06"
    )
    assert taken == f"{NUMBER} (2)"
    missing, _ = await _two_files(
        repo, resource_store, tmp_path / "b", main_release="2015-01-01", other_variant="3", other_release=None
    )
    assert missing == f"{NUMBER} (3)"


@pytest.mark.asyncio(loop_scope="function")
async def test_carry_over_subtitles_follows_sibling_folder(repo: Repository, tmp_path: Path) -> None:
    """整理被打断后补字幕: 兄弟条目的视频在「番号 (区分)」目录, 链接侧的字幕也跟着落在带区分的目录."""
    from amane.db.models import OrganizeIntent
    from amane.handlers.file import _carry_over_subtitles

    root = tmp_path / "lib"
    links = tmp_path / "links"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE,
        name="lib",
        path=str(root),
        write_nfo=False,
        copy_resources=[],
        link_template=str(links / "{number}" / "{number}"),
    )
    assert lib.id is not None
    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2009")
    assert other.id is not None
    placed = root / f"{NUMBER} (2009)" / f"{NUMBER}.mp4"
    placed.parent.mkdir(parents=True)
    placed.write_bytes(b"v")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / f"{NUMBER}.zh.srt").write_text("sub")
    media = await repo.create_media_file(
        lib.id, path=str(placed), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=other.id
    )
    intent = OrganizeIntent(
        media_file_id=media.id or 0,
        source_path=str(inbox / f"{NUMBER}.mp4"),
        dest_path=str(placed),
        library_root=str(root),
    )

    await _carry_over_subtitles(repo, media, intent, lib, None, None)

    assert (links / f"{NUMBER} (2009)" / f"{NUMBER}.zh.srt").exists()
    assert not (links / NUMBER).exists()
