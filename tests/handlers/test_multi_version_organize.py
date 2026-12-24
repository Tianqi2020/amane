"""「两个都留」的第二份按多版本名落盘; 同文件夹两个版本时字幕各归各的, 回收一份不带走另一份的东西."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import DuplicateResolution, MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.duplicates import trash_media_file
from amane.handlers.multi_version import keep_both_names, looks_same_file
from amane.library import MEDIA_EXTENSIONS, TrashBatch, TrashBatchKind
from amane.media import ResourceStore
from amane.parsing import parse_file_info
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

pytestmark = pytest.mark.asyncio(loop_scope="function")

NUMBER = "AIAV-001"
SRT = "1\n00:00:01,000 --> 00:00:03,000\n这是测试用的中文字幕内容。\n"


async def _library(repo: Repository, tmp_path: Path) -> tuple[int, Path]:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="lib", path=str(root), copy_resources=[])
    assert lib.id is not None
    return lib.id, root


async def _file(repo: Repository, lib_id: int, root: Path, meta_id: int, relative: str) -> int:
    video = root / relative
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(relative.encode())
    media = await repo.create_media_file(
        lib_id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media.id is not None
    return media.id


async def _organize(repo: Repository, store: ResourceStore, lib_id: int, *ids: int):
    handler = OrganizeHandler(repo, HotSettings(nfo=NfoConfig(duplicate_check=True)), store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=list(ids)))
    assert result.result is not None
    return result.result


async def _two_organized(repo: Repository, store: ResourceStore, tmp_path: Path) -> tuple[int, Path, int, int]:
    lib_id, root = await _library(repo, tmp_path)
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    first = await _file(repo, lib_id, root, meta.id, f"a/{NUMBER}.mp4")
    second = await _file(repo, lib_id, root, meta.id, f"b/{NUMBER}.mp4")
    (root / "b" / f"{NUMBER}.chs.srt").write_text(SRT, encoding="utf-8")
    assert (await _organize(repo, store, lib_id, first)).conflicted == 1  # 两份都没整理时先被查重拦一份
    review = await repo.get_duplicate_review_by_media(first)
    assert review is not None and review.id is not None
    await repo.resolve_duplicate(review.id, DuplicateResolution.KEEP_BOTH, [second])
    assert (await _organize(repo, store, lib_id, first)).organized == 1
    result = await _organize(repo, store, lib_id, second)
    assert (result.organized, result.conflicted) == (1, 0), result.conflicts
    return lib_id, root, first, second


async def _path(repo: Repository, media_id: int) -> Path:
    media = await repo.get_media_file(media_id)
    assert media is not None
    return Path(media.path)


async def test_keep_both_second_copy_gets_version_name(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root, first, second = await _two_organized(repo, resource_store, tmp_path)
    folder = root / NUMBER
    one, two = await _path(repo, first), await _path(repo, second)
    assert one == folder / f"{NUMBER}.mp4" and one.read_bytes() == f"a/{NUMBER}.mp4".encode()
    assert (
        two.parent == folder and two.name.startswith(f"{NUMBER} - ") and two.read_bytes() == f"b/{NUMBER}.mp4".encode()
    )
    assert (folder / f"{two.stem}.chs.srt").exists()
    assert (folder / f"{two.stem}.nfo").exists() and (folder / f"{NUMBER}.nfo").exists()
    # 再整理一遍: 名字不变, 第一份不把第二份的字幕拿走.
    await _organize(repo, resource_store, lib_id, first, second)
    assert await _path(repo, first) == one and await _path(repo, second) == two
    assert (folder / f"{two.stem}.chs.srt").exists()
    assert not (folder / f"{NUMBER}.chs.srt").exists()


async def test_trashing_one_version_leaves_the_other_and_shared_subtitle(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root, _first, second = await _two_organized(repo, resource_store, tmp_path)
    folder = root / NUMBER
    two = await _path(repo, second)
    (folder / "abc.txt").write_text("x")
    shared = folder / "AIAV-001.cht.srt"  # 按名字属于第一份
    shared.write_text(SRT, encoding="utf-8")
    media = await repo.get_media_file(second)
    library = await repo.get_library(lib_id)
    assert media is not None and library is not None
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    await trash_media_file(repo, media, library, batch, media_extensions=MEDIA_EXTENSIONS, number=NUMBER)
    assert not two.exists() and not (folder / f"{two.stem}.chs.srt").exists()
    assert not (folder / f"{two.stem}.nfo").exists()
    assert (folder / f"{NUMBER}.mp4").exists() and (folder / f"{NUMBER}.nfo").exists() and shared.exists()


async def test_folder_with_another_numbers_files_is_not_moved_whole(repo: Repository, tmp_path: Path) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    media_id = await _file(repo, lib_id, root, meta.id, f"{NUMBER}/{NUMBER}.mp4")
    other = root / NUMBER / "BBCD-002.chs.srt"
    other.write_text(SRT, encoding="utf-8")
    media = await repo.get_media_file(media_id)
    library = await repo.get_library(lib_id)
    assert media is not None and library is not None
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    await trash_media_file(repo, media, library, batch, media_extensions=MEDIA_EXTENSIONS, number=NUMBER)
    assert other.exists() and not (root / NUMBER / f"{NUMBER}.mp4").exists()


@pytest.mark.parametrize("name", [f"{NUMBER} - 版本2.mp4", f"{NUMBER} - 1080p 字幕.mp4", f"{NUMBER} - 无字幕.mp4"])
def test_version_names_still_parse_as_the_same_film(name: str) -> None:
    info = parse_file_info(name)
    assert (info.number, info.cd) == (NUMBER, None)


async def test_keep_both_names_shown_before_choosing(repo: Repository, tmp_path: Path) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    first = await _file(repo, lib_id, root, meta.id, f"{NUMBER}/{NUMBER}.mp4")  # 已经在位置上
    second = await _file(repo, lib_id, root, meta.id, f"inbox/{NUMBER}.mp4")
    media, other = await repo.get_media_file(second), await repo.get_media_file(first)
    assert media is not None and other is not None
    assert await keep_both_names(repo, media, other, meta) == (f"{NUMBER}.mp4", f"{NUMBER} - 版本2.mp4")
    assert not looks_same_file(media, other)
