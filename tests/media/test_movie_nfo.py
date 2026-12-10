"""弃置片的 movie.nfo 副本: 单片文件夹补写、多片不写、别人写的不覆盖、改 NFO 后同步、删除、测试模式可撤回."""

from __future__ import annotations

from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.library.journal import ChangeJournal
from amane.library.rules import DEFAULT_TRAILER_PATTERN
from amane.library.undo import plan_undo, undo_fs_entry
from amane.media.movie_nfo import (
    MOVIE_NFO_NAME,
    MirrorOutcome,
    ensure_movie_nfo,
    mirror_source_name,
    remove_movie_nfo,
    render_mirror,
)
from amane.media.nfo_marks import patch_nfo_discard_mark, patch_nfo_rating

NFO = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<movie>\n  <title>T</title>\n  <rating>7.00</rating>\n</movie>\n'


def _folder(tmp_path: Path, *, nfo: str | None = NFO) -> tuple[Path, Path]:
    folder = tmp_path / "lib" / "ABC-123"
    folder.mkdir(parents=True)
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")
    if nfo is not None:
        (folder / "ABC-123.nfo").write_text(nfo, encoding="utf-8")
    return folder, folder / "ABC-123.mp4"  # 正片已不在磁盘上


def test_render_mirror_keeps_declaration_first_and_marks_source() -> None:
    data = render_mirror(NFO.encode(), "ABC-123.nfo")
    assert data is not None
    text = data.decode()
    assert text.startswith('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<!-- amane-movie-nfo ')
    assert text.endswith("<movie>\n  <title>T</title>\n  <rating>7.00</rating>\n</movie>\n")
    assert mirror_source_name(data) == "ABC-123.nfo"
    assert render_mirror(data, "ABC-123.nfo") == data  # 重复渲染不叠加标记


def test_render_mirror_handles_bom_crlf_and_double_hyphen_names() -> None:
    raw = b"\xef\xbb\xbf" + NFO.replace("\n", "\r\n").encode()
    data = render_mirror(raw, "A--B 中.nfo")
    assert data is not None and data.startswith(b"\xef\xbb\xbf<?xml")
    assert b"\r\n" in data and mirror_source_name(data) == "A--B 中.nfo"
    assert b"--" not in data[: data.index(b"-->")].replace(b"<!--", b"")  # 注释里没有连续减号


@pytest.mark.asyncio
async def test_single_film_folder_gets_movie_nfo(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.WRITTEN
    mirror = (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    assert "<title>T</title>" in mirror and mirror_source_name(mirror.encode()) == "ABC-123.nfo"
    again = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)
    assert again.outcome is MirrorOutcome.UNCHANGED


@pytest.mark.asyncio
async def test_multi_film_folder_is_not_written(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / "ABC-124.mp4").write_bytes(b"other film")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.SKIPPED_MULTI
    assert not (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_foreign_movie_nfo_is_not_overwritten(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / MOVIE_NFO_NAME).write_text("<movie><title>别人写的</title></movie>", encoding="utf-8")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.SKIPPED_FOREIGN and result.reason
    assert (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8") == "<movie><title>别人写的</title></movie>"
    removed = await remove_movie_nfo(folder)
    assert removed.outcome is MirrorOutcome.NOT_MIRROR and (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_identical_existing_copy_is_adopted(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / MOVIE_NFO_NAME).write_text(NFO, encoding="utf-8")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.WRITTEN
    assert mirror_source_name((folder / MOVIE_NFO_NAME).read_bytes()) == "ABC-123.nfo"


@pytest.mark.asyncio
async def test_emby_made_trailer_nfo_is_reported_not_deleted(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    emby = folder / "ABC-123-trailer.nfo"
    emby.write_text("<movie><title>emby</title></movie>", encoding="utf-8")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.WRITTEN
    assert result.emby_nfos == ["ABC-123-trailer.nfo"]
    assert "Emby" in result.warnings[0] and "ABC-123-trailer.nfo" in result.warnings[0]
    assert emby.exists()


@pytest.mark.asyncio
async def test_no_nfo_or_only_emby_nfo_writes_nothing(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path, nfo=None)
    assert (await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)).outcome is MirrorOutcome.NO_NFO
    (folder / "ABC-123-trailer.nfo").write_text("<movie/>", encoding="utf-8")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.SKIPPED_SOURCE
    assert not (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_rewriting_nfo_syncs_movie_nfo(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    # 标签补丁 (弃置标记)、评分补丁各走一次 nfo_marks 的写入出口
    marked = await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig())
    assert marked.outcome.value == "changed"
    assert "弃置" in (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    rated = await patch_nfo_rating(video, rating=9.5, options=NfoConfig())
    assert rated.outcome.value == "changed"

    nfo_text = (folder / "ABC-123.nfo").read_text(encoding="utf-8")
    mirror = (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    assert "<rating>9.50</rating>" in mirror
    assert mirror.encode() == render_mirror(nfo_text.encode(), "ABC-123.nfo")


@pytest.mark.asyncio
async def test_rewriting_nfo_without_mirror_creates_none(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)

    await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig())

    assert not (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_foreign_movie_nfo_is_not_synced(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / MOVIE_NFO_NAME).write_text("<movie><title>别人写的</title></movie>", encoding="utf-8")

    await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig())

    assert (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8") == "<movie><title>别人写的</title></movie>"


@pytest.mark.asyncio
async def test_remove_movie_nfo(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    result = await remove_movie_nfo(folder)

    assert result.outcome is MirrorOutcome.REMOVED and not (folder / MOVIE_NFO_NAME).exists()
    assert (await remove_movie_nfo(folder)).outcome is MirrorOutcome.NOT_FOUND


@pytest.mark.asyncio
async def test_test_mode_journals_and_undoes_movie_nfo(tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
    folder, video = _folder(tmp_path)
    lib_root = tmp_path / "lib"

    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, library_root=lib_root)
    await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig(), library_root=lib_root)
    assert "弃置" in (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    await remove_movie_nfo(folder, library_root=lib_root)
    assert not (folder / MOVIE_NFO_NAME).exists()

    entries = test_mode_journal.effective_entries()
    plan = plan_undo(entries)
    for entry in sorted(entries, key=lambda e: e.seq, reverse=True):
        undo_fs_entry(entry, plan.get(entry.seq))

    assert not (folder / MOVIE_NFO_NAME).exists()  # 创建被撤回
    assert (folder / "ABC-123.nfo").read_text(encoding="utf-8") == NFO  # NFO 也回到弃置前
