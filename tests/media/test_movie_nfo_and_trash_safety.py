"""movie.nfo 覆盖前留底、NFO 还原失败不丢文件、清空回收目录时 junction 只删链接 (Q497). 只从原有的函数进."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

import pytest

from amane.library import delete_target, fsops
from amane.library.outputs import OutputsStore, set_outputs
from amane.library.recycle import RecycleBatch, recycle
from amane.media import nfo_backup
from amane.media.movie_nfo import MOVIE_NFO_NAME, ensure_movie_nfo, sync_after_write
from tests.helpers import make_junction

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def outputs_store(tmp_path: Path) -> Iterator[None]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    previous = set_outputs(created)
    yield
    set_outputs(previous)
    created.close()


@pytest.mark.asyncio
async def test_a_hand_edited_movie_nfo_is_kept_before_it_is_rewritten(tmp_path: Path, outputs_store: None) -> None:
    """(Q497) 副本正文被人改过: 改写前原样挪进回收目录."""
    root = tmp_path / "lib"
    folder = root / "ABC-123"
    folder.mkdir(parents=True)
    source = folder / "ABC-123.nfo"
    source.write_text("<movie>\n  <title>old</title>\n</movie>\n", encoding="utf-8")
    await ensure_movie_nfo(folder / "ABC-123.mp4", trailer_pattern="-trailer", library_root=root)
    mirror = folder / MOVIE_NFO_NAME
    mirror.write_text(mirror.read_text(encoding="utf-8").replace("old", "USER EDIT"), encoding="utf-8")
    edited = mirror.read_text(encoding="utf-8")
    source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")

    sync_after_write(source, library_root=root)

    assert "<title>new</title>" in mirror.read_text(encoding="utf-8")
    assert [p.read_text(encoding="utf-8") for p in (root / ".amane_trash").rglob(MOVIE_NFO_NAME)] == [edited]


@pytest.mark.asyncio
async def test_a_failed_nfo_restore_keeps_both_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(Q497) 备份挪不动: 现有 NFO 和备份都原样在."""
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("now", encoding="utf-8")
    backup = tmp_path / "ABC-123.nfo.bak"
    backup.write_text("first", encoding="utf-8")
    real = fsops.rename

    def rename(source: Path, dest: Path) -> None:
        if source == backup:
            raise PermissionError("locked")
        real(source, dest)

    monkeypatch.setattr(fsops, "rename", rename)

    await nfo_backup.restore_nfo_backup(tmp_path / "ABC-123.mp4", library_root=tmp_path)

    assert nfo.exists() and backup.exists()
    assert (nfo.read_text(encoding="utf-8"), backup.read_text(encoding="utf-8")) == ("now", "first")


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_a_junction_in_the_trash_is_removed_as_a_link(tmp_path: Path) -> None:
    """(Q497) 回收目录里混进 junction: 清得掉, 链接目标不动."""
    root = tmp_path / "lib"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"x")
    source = root / "work"
    source.mkdir()
    make_junction(source / "j", target)
    recycle(source, library_root=root, batch=RecycleBatch.start())
    batch = next(p for p in (root / ".amane_trash").iterdir() if p.is_dir())

    outcome = delete_target.sync(batch, library_root=root)

    assert outcome.status == "deleted", outcome.error
    assert not os.path.lexists(batch)
    assert (target / "keep.bin").read_bytes() == b"x"
