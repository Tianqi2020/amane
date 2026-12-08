"""重复影片处理时回收视频: 番号文件夹满足条件时整个挪走, 否则只挪视频与外挂字幕."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Library, MediaFile
from amane.handlers.duplicates import trash_media_file
from amane.library import TrashBatch, TrashBatchKind
from amane.library.journal import ChangeJournal
from amane.library.undo import UndoStatus, undo_fs_entry

if TYPE_CHECKING:
    from amane.db.repository import Repository

NUMBER = "AIAV-001"
EXTENSIONS = frozenset({".mp4", ".mkv"})


async def _setup(repo: Repository, tmp_path: Path) -> tuple[Library, Path]:
    root = tmp_path / "lib"
    root.mkdir()
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    return library, Path(library.path)


async def _add(repo: Repository, library: Library, video: Path, *, on_disk: bool = True) -> MediaFile:
    assert library.id is not None
    video.parent.mkdir(parents=True, exist_ok=True)
    if on_disk:
        video.write_bytes(b"v")
    return await repo.create_media_file(library.id, path=str(video), number=NUMBER)


def _populate(folder: Path) -> None:
    """番号文件夹里的配套文件: NFO、图片、剧照子目录、预告片、外挂字幕."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{NUMBER}.nfo").write_text("<movie/>", encoding="utf-8")
    (folder / "poster.jpg").write_bytes(b"p")
    (folder / f"{NUMBER}-trailer.mp4").write_bytes(b"t")
    (folder / f"{NUMBER}.srt").write_text("sub", encoding="utf-8")
    (folder / "extrafanart").mkdir(exist_ok=True)
    (folder / "extrafanart" / "1.jpg").write_bytes(b"x")


def _trashed(root: Path) -> list[str]:
    trash = root / ".amane_trash"
    if not trash.is_dir():
        return []
    return sorted(
        "/".join(p.relative_to(trash).parts[1:])
        for p in trash.rglob("*")
        if p.is_file() and p.name != ".amane-batch.json"
    )


async def _trash(repo: Repository, media: MediaFile, library: Library, **kwargs) -> Path:
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    return await trash_media_file(repo, media, library, batch, media_extensions=EXTENSIONS, **kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_number_folder_trashed_whole_and_empty_series_removed(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / "Series" / f"{NUMBER} [1080p]"
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)

    trashed = await _trash(repo, media, library)

    assert not folder.exists()
    assert not (root / "Series").exists()  # 系列文件夹因此变空, 一并删除
    assert root.is_dir()
    assert trashed.is_file() and trashed.name == f"{NUMBER}.mp4"
    assert _trashed(root) == sorted(
        f"Series/{folder.name}/{name}"
        for name in (
            f"{NUMBER}.mp4",
            f"{NUMBER}.nfo",
            f"{NUMBER}.srt",
            f"{NUMBER}-trailer.mp4",
            "extrafanart/1.jpg",
            "poster.jpg",
        )
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_series_folder_with_other_content_is_kept(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / "Series" / NUMBER
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)
    sibling = root / "Series" / "OTHER-002"
    sibling.mkdir()
    (sibling / "OTHER-002.mp4").write_bytes(b"v")

    await _trash(repo, media, library)

    assert not folder.exists()
    assert (sibling / "OTHER-002.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("other_video", [f"{NUMBER}-CD2.mkv", "extra/bonus.mp4"])
async def test_other_video_in_folder_trashes_only_video(repo: Repository, tmp_path: Path, other_video: str) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / NUMBER
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)
    (folder / other_video).parent.mkdir(parents=True, exist_ok=True)
    (folder / other_video).write_bytes(b"v")

    await _trash(repo, media, library)

    assert _trashed(root) == [f"{NUMBER}/{NUMBER}.mp4", f"{NUMBER}/{NUMBER}.srt"]
    assert (folder / other_video).exists()
    assert (folder / f"{NUMBER}.nfo").exists() and (folder / "extrafanart" / "1.jpg").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_other_media_row_under_folder_trashes_only_video(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / NUMBER
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)
    await _add(repo, library, folder / "elsewhere" / "pointer.strm", on_disk=False)

    await _trash(repo, media, library)

    assert _trashed(root) == [f"{NUMBER}/{NUMBER}.mp4", f"{NUMBER}/{NUMBER}.srt"]
    assert (folder / f"{NUMBER}.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_video_directly_in_library_root_trashes_only_video(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    media = await _add(repo, library, root / f"{NUMBER}.mp4")
    (root / f"{NUMBER}.srt").write_text("sub", encoding="utf-8")
    (root / "keep.txt").write_text("k", encoding="utf-8")

    await _trash(repo, media, library)

    assert _trashed(root) == [f"{NUMBER}.mp4", f"{NUMBER}.srt"]
    assert (root / "keep.txt").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_not_named_after_number_trashes_only_video(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / "inbox"
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    (folder / "notes.txt").write_text("n", encoding="utf-8")

    await _trash(repo, media, library)

    assert _trashed(root) == [f"inbox/{NUMBER}.mp4"]
    assert (folder / "notes.txt").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_of_longer_number_trashes_only_video(repo: Repository, tmp_path: Path) -> None:
    """番号是文件夹名的前缀但后面还接着数字时, 那是另一部片的文件夹."""
    library, root = await _setup(repo, tmp_path)
    folder = root / f"{NUMBER}9"
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)

    await _trash(repo, media, library, number=NUMBER)

    assert folder.exists()
    assert _trashed(root) == [f"{NUMBER}9/{NUMBER}.mp4", f"{NUMBER}9/{NUMBER}.srt"]


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_name_match_ignores_case(repo: Repository, tmp_path: Path) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / "aiav-001 extra"
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)

    await _trash(repo, media, library, number=NUMBER)

    assert not folder.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_trash_is_undoable_in_test_mode(
    repo: Repository, tmp_path: Path, test_mode_journal: ChangeJournal
) -> None:
    library, root = await _setup(repo, tmp_path)
    folder = root / "Series" / NUMBER
    media = await _add(repo, library, folder / f"{NUMBER}.mp4")
    _populate(folder)

    await _trash(repo, media, library)
    assert not folder.exists()

    statuses = [undo_fs_entry(entry).status for entry in reversed(test_mode_journal.effective_entries())]
    assert UndoStatus.FAILED not in statuses
    assert (folder / f"{NUMBER}.mp4").exists()
    assert (folder / f"{NUMBER}.nfo").exists() and (folder / "extrafanart" / "1.jpg").exists()
