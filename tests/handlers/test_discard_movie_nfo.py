"""DISCARD_MOVIE_NFO: 给已弃置的影片一次性补写 movie.nfo; 只读弃置记录, 不联网、不改数据库."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.handlers import DiscardMovieNfoHandler, DiscardMovieNfoPayload, LibraryTaskLocks
from amane.media.movie_nfo import MirrorOutcome

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.models import Library
    from amane.db.repository import Repository

NFO = '<?xml version="1.0" encoding="UTF-8"?>\n<movie><title>T</title><tag>弃置</tag></movie>\n'


async def _library(repo: Repository, tmp_path: Path) -> tuple[Library, Path]:
    root = tmp_path / "lib"
    root.mkdir(exist_ok=True)
    library = await repo.get_library(1) or await repo.create_library(name="t", path=str(root))
    return library, root


async def _discarded(repo: Repository, library: Library, folder: Path, number: str, *, stem: str | None = None) -> None:
    """弃置状态的影片: 正片已不在, 文件夹里留着 NFO 与预告片."""
    folder.mkdir(parents=True, exist_ok=True)
    meta = await repo.upsert_metadata(number=number, title=number)
    assert meta.id is not None and library.id is not None
    video = folder / f"{stem or number}.mp4"
    record = DiscardRecord(
        reasons=["x"],
        comment="c",
        archives=[
            DiscardedArchive(
                library_id=library.id,
                archive_path=str(folder.parent / f"{number}.rar"),
                video=DiscardedMember(path=str(video), size=10),
            )
        ],
    )
    await repo.apply_metadata_discard(meta.id, record, [])


async def _run(repo: Repository, locks: LibraryTaskLocks | None = None):
    result = await DiscardMovieNfoHandler(repo, HotSettings(), library_locks=locks).handle(DiscardMovieNfoPayload())
    assert result.success is True and result.result is not None
    return result.result


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_writes_skips_and_reports(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    # A: 单片文件夹, 带 Emby 自建的预告片 NFO -> 补写并提示
    a = root / "AAA-001"
    await _discarded(repo, library, a, "AAA-001")
    (a / "AAA-001.nfo").write_text(NFO, encoding="utf-8")
    (a / "AAA-001-trailer.mp4").write_bytes(b"t")
    (a / "AAA-001-trailer.nfo").write_text("<movie/>", encoding="utf-8")
    # B: 文件夹里还有别的影片 -> 跳过
    b = root / "BBB-001"
    await _discarded(repo, library, b, "BBB-001")
    (b / "BBB-001.nfo").write_text(NFO, encoding="utf-8")
    (b / "BBB-002.mp4").write_bytes(b"other")
    # C: 已有别人写的 movie.nfo -> 跳过且不覆盖
    c = root / "CCC-001"
    await _discarded(repo, library, c, "CCC-001")
    (c / "CCC-001.nfo").write_text(NFO, encoding="utf-8")
    (c / "movie.nfo").write_text("<movie><title>别人写的</title></movie>", encoding="utf-8")
    # D: 没弃置的影片不处理
    d = root / "DDD-001"
    d.mkdir()
    (d / "DDD-001.nfo").write_text(NFO, encoding="utf-8")
    await repo.upsert_metadata(number="DDD-001", title="D")

    result = await _run(repo)

    by_number = {item.number: item for item in result.items}
    assert set(by_number) == {"AAA-001", "BBB-001", "CCC-001"}
    assert by_number["AAA-001"].outcome is MirrorOutcome.WRITTEN and by_number["AAA-001"].notes
    assert by_number["BBB-001"].outcome is MirrorOutcome.SKIPPED_MULTI and by_number["BBB-001"].reason
    assert by_number["CCC-001"].outcome is MirrorOutcome.SKIPPED_FOREIGN
    assert "Emby 会读这份 movie.nfo" in (by_number["CCC-001"].reason or "")
    assert (result.written, result.skipped, result.failed, result.emby_nfo_folders) == (1, 2, 0, 1)
    assert result.foreign_folders == 1
    assert "<title>T</title>" in (a / "movie.nfo").read_text(encoding="utf-8")
    assert not (b / "movie.nfo").exists() and not (d / "movie.nfo").exists()
    assert (c / "movie.nfo").read_text(encoding="utf-8") == "<movie><title>别人写的</title></movie>"
    assert (a / "AAA-001-trailer.nfo").exists()  # Emby 自建的不删

    again = await _run(repo)
    assert (again.written, again.unchanged) == (0, 1)  # 重复触发不改文件


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_twice_for_segment_named_video(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    folder = root / "ABC-123"
    await _discarded(repo, library, folder, "ABC-123", stem="ABC-123-C")
    (folder / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")

    first = await _run(repo)
    second = await _run(repo)

    assert first.written == 1 and second.unchanged == 1 and second.skipped == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_two_discarded_films_in_one_folder_write_nothing(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    shared = root / "shared"
    for number in ("AAA-001", "BBB-002"):
        await _discarded(repo, library, shared, number)
        (shared / f"{number}.nfo").write_text(NFO, encoding="utf-8")
        (shared / f"{number}-trailer.mp4").write_bytes(b"t")

    result = await _run(repo)

    assert result.written == 0 and result.skipped == 2
    assert not (shared / "movie.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_skips_busy_library_as_skipped_busy(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    folder = root / "AAA-001"
    await _discarded(repo, library, folder, "AAA-001")
    (folder / "AAA-001.nfo").write_text(NFO, encoding="utf-8")
    locks = LibraryTaskLocks()
    assert library.id is not None
    lock = await locks.get(library.id)

    async with lock:
        busy = await _run(repo, locks)

    assert busy.skipped_busy == 1 and busy.failed == 0 and busy.written == 0
    assert not (folder / "movie.nfo").exists()
    assert (await _run(repo, locks)).written == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_leaves_sole_movie_nfo_alone(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    folder = root / "AAA-001"
    await _discarded(repo, library, folder, "AAA-001")
    (folder / "Movie.nfo").write_text(NFO, encoding="utf-8")
    (folder / "AAA-001-trailer.mp4").write_bytes(b"t")

    result = await _run(repo)

    assert result.written == 0 and result.skipped == 1
    assert (folder / "Movie.nfo").read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_sole_movie_nfo_reports_skipped_source(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    folder = root / "AAA-001"
    await _discarded(repo, library, folder, "AAA-001")
    (folder / "movie.nfo").write_text(NFO, encoding="utf-8")  # 影片唯一的 NFO 就叫 movie.nfo, 没有 AAA-001.nfo

    result = await _run(repo)

    assert [i.outcome for i in result.items] == [MirrorOutcome.SKIPPED_SOURCE]
    assert "Emby 已能读到" in (result.items[0].reason or "")
    assert (folder / "movie.nfo").read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_processes_every_discarded_film_once(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    for i in range(1, 4):
        folder = root / f"AAA-00{i}"
        await _discarded(repo, library, folder, f"AAA-00{i}")
        (folder / f"AAA-00{i}.nfo").write_text(NFO, encoding="utf-8")

    result = await _run(repo)

    assert result.written == 3 and result.skipped == 0
