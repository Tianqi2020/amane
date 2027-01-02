"""弃置片的 movie.nfo 副本: 单片文件夹补写、多片不写、别人写的不覆盖、改 NFO 后同步、删除、测试模式可撤回."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import NfoConfig
from amane.library import outputs
from amane.library.journal import ChangeJournal
from amane.library.outputs import OutputsStore, set_outputs
from amane.library.rules import DEFAULT_TRAILER_PATTERN
from amane.library.trash import TrashBatch
from amane.library.undo import plan_undo, undo_fs_entry
from amane.media import movie_nfo
from amane.media.movie_nfo import (
    MOVIE_NFO_NAME,
    MirrorOutcome,
    ensure_movie_nfo,
    mirror_source_name,
    remove_movie_nfo,
    render_mirror,
    sync_after_write,
)
from amane.media.nfo_marks import patch_nfo_discard_mark, patch_nfo_rating

if TYPE_CHECKING:
    from collections.abc import Iterator

NFO = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<movie>\n  <title>T</title>\n  <rating>7.00</rating>\n</movie>\n'


@pytest.fixture(autouse=True)
def outputs_store(tmp_path: Path) -> Iterator[None]:
    """(fork) movie.nfo 副本改写前要认得出是不是自己写的, 得有成果清单."""
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    previous = set_outputs(created)
    yield
    set_outputs(previous)
    created.close()


async def _remove(folder: Path, library_root: Path | None = None):
    return await remove_movie_nfo(folder, library_root=library_root or folder.parent, batch=TrashBatch.start())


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
    removed = await _remove(folder)
    assert removed.outcome is MirrorOutcome.NOT_MIRROR and (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_identical_existing_copy_is_not_adopted(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / MOVIE_NFO_NAME).write_text(NFO, encoding="utf-8")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.SKIPPED_FOREIGN
    assert (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8") == NFO  # 不收编别人的文件
    assert (await _remove(folder)).outcome is MirrorOutcome.NOT_MIRROR and (folder / MOVIE_NFO_NAME).exists()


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

    result = await _remove(folder)

    assert result.outcome is MirrorOutcome.REMOVED and not (folder / MOVIE_NFO_NAME).exists()
    assert (await _remove(folder)).outcome is MirrorOutcome.NOT_FOUND


@pytest.mark.asyncio
async def test_test_mode_journals_and_undoes_movie_nfo(tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
    folder, video = _folder(tmp_path)
    lib_root = tmp_path / "lib"

    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, library_root=lib_root)
    await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig(), library_root=lib_root)
    assert "弃置" in (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    await _remove(folder, lib_root)
    assert not (folder / MOVIE_NFO_NAME).exists()

    entries = test_mode_journal.effective_entries()
    plan = plan_undo(entries)
    for entry in sorted(entries, key=lambda e: e.seq, reverse=True):
        undo_fs_entry(entry, plan.get(entry.seq))

    assert not (folder / MOVIE_NFO_NAME).exists()  # 创建被撤回
    assert (folder / "ABC-123.nfo").read_text(encoding="utf-8") == NFO  # NFO 也回到弃置前


# ---- 第 1 轮修补: 不丢数据、不误写


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["movie.nfo", "Movie.nfo", "MOVIE.NFO"])
async def test_sole_nfo_named_movie_is_never_touched(tmp_path: Path, name: str) -> None:
    folder, video = _folder(tmp_path, nfo=None)
    sole = folder / name
    sole.write_text(NFO, encoding="utf-8")

    # 弃置路径: 把 movie.nfo 当「刚打过标签的 NFO」传入; 补齐路径: 自己找
    given = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, source=sole)
    found = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)
    removed = await _remove(folder)

    assert given.outcome is MirrorOutcome.SKIPPED_SOURCE and found.outcome in (
        MirrorOutcome.SKIPPED_SOURCE,
        MirrorOutcome.NO_NFO,
    )
    assert removed.outcome is MirrorOutcome.NOT_MIRROR
    # Linux 上 glob 区分大小写, MOVIE.NFO 不匹配 "*.nfo": 按后缀不分大小写数
    nfos = [f for f in folder.iterdir() if f.suffix.casefold() == ".nfo"]
    assert sole.read_text(encoding="utf-8") == NFO and len(nfos) == 1


@pytest.mark.asyncio
async def test_sole_movie_nfo_survives_marker_patch_and_sync(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path, nfo=None)
    (folder / "movie.nfo").write_text(NFO, encoding="utf-8")

    await patch_nfo_discard_mark(video, discarded=True, options=NfoConfig())

    text = (folder / "movie.nfo").read_text(encoding="utf-8")
    assert "弃置" in text and "amane-movie-nfo" not in text  # 补丁照常, 但没有被当成副本


@pytest.mark.asyncio
async def test_copy_pointing_at_another_file_is_not_removed(tmp_path: Path) -> None:
    folder, _video = _folder(tmp_path)
    other = folder / "ZZZ-999.nfo"
    other.write_text("<movie><title>Z</title></movie>", encoding="utf-8")
    forged = render_mirror(b"<movie><title>Z</title></movie>", "ZZZ-999.nfo")
    assert forged is not None
    (folder / MOVIE_NFO_NAME).write_bytes(forged)

    assert (await _remove(folder)).outcome is MirrorOutcome.REMOVED  # 来源在、内容一致: 确是副本

    (folder / MOVIE_NFO_NAME).write_bytes(forged)
    other.write_text("<movie><title>改过了</title></movie>", encoding="utf-8")
    stale = await _remove(folder)
    assert stale.outcome is MirrorOutcome.NOT_MIRROR and "不一致" in (stale.reason or "")
    other.unlink()
    gone = await _remove(folder)
    assert gone.outcome is MirrorOutcome.NOT_MIRROR and "不在同一文件夹" in (gone.reason or "")
    assert (folder / MOVIE_NFO_NAME).read_bytes() == forged


@pytest.mark.asyncio
async def test_remove_moves_copy_into_library_trash(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    result = await _remove(folder, tmp_path / "lib")

    assert result.outcome is MirrorOutcome.REMOVED
    trashed = list((tmp_path / "lib" / ".amane_trash").rglob("movie.nfo"))
    assert len(trashed) == 1 and mirror_source_name(trashed[0].read_bytes()) == "ABC-123.nfo"


@pytest.mark.asyncio
async def test_two_discarded_films_in_one_folder_write_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "lib" / "shared"
    folder.mkdir(parents=True)
    for number in ("AAA-001", "BBB-002"):
        (folder / f"{number}.nfo").write_text(NFO, encoding="utf-8")
        (folder / f"{number}-trailer.mp4").write_bytes(b"t")

    result = await ensure_movie_nfo(folder / "BBB-002.mp4", trailer_pattern=DEFAULT_TRAILER_PATTERN, number="BBB-002")

    assert result.outcome is MirrorOutcome.SKIPPED_MULTI and "aaa-001" in (result.reason or "")
    assert not (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_flat_library_root_never_gets_movie_nfo(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    (root / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    (root / "ABC-123-trailer.mp4").write_bytes(b"t")

    result = await ensure_movie_nfo(
        root / "ABC-123.mp4", trailer_pattern=DEFAULT_TRAILER_PATTERN, library_root=root, number="ABC-123"
    )

    assert result.outcome is MirrorOutcome.SKIPPED_MULTI and "库根" in (result.reason or "")
    assert not (root / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_segments_of_one_film_count_as_one(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / "ABC-123-CD2.nfo").write_text("<movie/>", encoding="utf-8")  # 分段痕迹归并为同一部

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, number="ABC-123")

    assert result.outcome is MirrorOutcome.WRITTEN


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", [".rmvb", ".m4v", ".m2ts", ".MKV"])
async def test_other_video_formats_count_as_another_film(tmp_path: Path, extension: str) -> None:
    folder, video = _folder(tmp_path)
    (folder / f"ABC-124{extension}").write_bytes(b"another film")

    result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert result.outcome is MirrorOutcome.SKIPPED_MULTI
    assert not (folder / MOVIE_NFO_NAME).exists()


@pytest.mark.asyncio
async def test_configured_extensions_are_honored(tmp_path: Path) -> None:
    folder, video = _folder(tmp_path)
    (folder / "ABC-124.xyzvid").write_bytes(b"another film")

    default = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)
    configured = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, video_extensions=[".xyzvid"])

    assert default.outcome is MirrorOutcome.WRITTEN  # 内置格式里没有 .xyzvid
    assert configured.outcome is MirrorOutcome.SKIPPED_MULTI


@pytest.mark.asyncio
async def test_repeated_backfill_for_segment_video_is_unchanged(tmp_path: Path) -> None:
    folder = tmp_path / "lib" / "ABC-123"
    folder.mkdir(parents=True)
    (folder / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")
    video = folder / "ABC-123-C.mp4"  # 视频名带分段后缀, 同名 NFO 不存在

    first = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, number="ABC-123")
    second = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, number="ABC-123")

    assert first.outcome is MirrorOutcome.WRITTEN
    assert second.outcome is MirrorOutcome.UNCHANGED
    assert mirror_source_name((folder / MOVIE_NFO_NAME).read_bytes()) == "ABC-123.nfo"


@pytest.mark.asyncio
async def test_write_nfo_exit_syncs_movie_nfo(tmp_path: Path) -> None:
    from amane.db.models import Metadata
    from amane.media import write_nfo

    folder, video = _folder(tmp_path)
    await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)

    assert await write_nfo(Metadata(number="ABC-123", title="新标题", plot="新简介"), folder / "ABC-123.nfo") is True

    mirror = (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")
    assert "新简介" in mirror and mirror_source_name(mirror.encode()) == "ABC-123.nfo"


def test_sync_after_write_returns_without_movie_nfo(tmp_path: Path) -> None:
    folder, _video = _folder(tmp_path)

    assert sync_after_write(folder / "ABC-123.nfo") is None  # 没有 movie.nfo: 不读内容直接返回
    (folder / "MOVIE.NFO").write_text(NFO, encoding="utf-8")
    assert sync_after_write(folder / "ABC-123.nfo") is None  # 有但不是副本


@pytest.mark.asyncio
async def test_folder_is_read_once_so_traces_are_never_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 查别的片的痕迹不另读一次目录: 第二次读失败时不会当成「只有这一部」."""
    folder, video = _folder(tmp_path)
    (folder / "XYZ-999.nfo").write_text(NFO, encoding="utf-8")
    real, reads = os.scandir, []

    def flaky(path: Any = ".") -> Any:
        if Path(path) == folder:
            reads.append(path)
            if len(reads) > 1:
                raise PermissionError("offline")
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", flaky)
        result = await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN)
    assert result.outcome is MirrorOutcome.SKIPPED_MULTI
    assert not (folder / "movie.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_copy_written_while_manifest_failed_is_still_ours_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q554: 清单插入失败时写下的副本, 重启 (内存备忘清空) 后仍认得是自己写的, 不再留一份."""
    folder, video = _folder(tmp_path)
    (folder / "movie.nfo").unlink(missing_ok=True)

    def broken(self: OutputsStore, rows: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    memo = outputs._current.unrecorded_path
    assert memo is not None
    memo.parent.mkdir(parents=True, exist_ok=True)  # 正常运行时数据目录早就在
    with monkeypatch.context() as patched:
        patched.setattr(OutputsStore, "append", broken)
        await ensure_movie_nfo(video, trailer_pattern=DEFAULT_TRAILER_PATTERN, library_root=folder.parent)
    first = (folder / "movie.nfo").read_bytes()
    movie_nfo._unrecorded.clear()  # 重启

    source = folder / "ABC-123.nfo"
    source.write_text(NFO.replace("7.00", "8.00"), encoding="utf-8")
    result = sync_after_write(source, library_root=folder.parent)

    assert result is not None and result.outcome is MirrorOutcome.WRITTEN
    assert (folder / "movie.nfo").read_bytes() != first
    assert not [p for p in folder.parent.rglob("*") if p.is_file() and p.read_bytes() == first]
