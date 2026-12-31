"""NFO 的三处不经 fsops 的原地写 (``nfo.write_nfo`` / ``movie_nfo`` / ``nfo_marks``) 写成功后补记成果清单, 以及备份失败回滚经 fsops."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.db.models import Metadata
from amane.library import fsops
from amane.library.outputs import OutputQuery, OutputsStore, output_owner, set_outputs
from amane.library.rules import DEFAULT_TRAILER_PATTERN
from amane.media import write_nfo
from amane.media.movie_nfo import MOVIE_NFO_NAME, MirrorOutcome, ensure_movie_nfo
from amane.media.nfo_marks import _write_nfo_bytes, patch_nfo_rating
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_until

NFO = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<movie>\n  <title>T</title>\n  <rating>7.00</rating>\n</movie>\n'


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


def rows_by_name(store: OutputsStore) -> dict[str, dict]:
    rows, _ = store.list_rows(OutputQuery(), limit=100)
    return {Path(r["path"]).name: r for r in rows}


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_records_create_then_replace_with_owner(store: OutputsStore, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "ABC-123.nfo"
    with output_owner(metadata_id=3, media_file_id=4, number="ABC-123"):
        assert await write_nfo(Metadata(number="ABC-123", title="A"), nfo, library_root=root) is True
        first = rows_by_name(store)["ABC-123.nfo"]
        assert await write_nfo(Metadata(number="ABC-123", title="B"), nfo, library_root=root) is True
    second = rows_by_name(store)["ABC-123.nfo"]
    assert (first["action"], first["kind"], first["metadata_id"]) == ("create", "nfo", 3)
    assert second["action"] == "replace" and second["size"] == nfo.stat().st_size and second["has_content"]
    assert store.content_of(second["id"]) == nfo.read_bytes()
    assert first["library_root"] == str(root)


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_record_survives_cancellation_of_the_awaiting_task(
    store: OutputsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判断「原来有没有」、写入、记录在同一个线程里: 等它的任务被取消, 线程仍把三步做完, 不会写了盘却漏记."""
    nfo = tmp_path / "ABC-123.nfo"
    started, release = threading.Event(), threading.Event()
    real_write = fsops.write_text_atomic

    def held_write(path: Path, text: str) -> None:
        started.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        real_write(path, text)

    monkeypatch.setattr(fsops, "write_text_atomic", held_write)
    task = asyncio.create_task(write_nfo(Metadata(number="ABC-123", title="A"), nfo))
    await wait_until(started.is_set)  # 写线程已经在干活, 取消不掉它了
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await wait_until(lambda: "ABC-123.nfo" in rows_by_name(store))
    assert nfo.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_movie_nfo_mirror_write_is_recorded(store: OutputsStore, tmp_path: Path) -> None:
    folder = tmp_path / "lib" / "ABC-123"
    folder.mkdir(parents=True)
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")
    (folder / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    result = await ensure_movie_nfo(
        folder / "ABC-123.mp4", trailer_pattern=DEFAULT_TRAILER_PATTERN, library_root=tmp_path / "lib"
    )
    assert result.outcome is MirrorOutcome.WRITTEN
    row = rows_by_name(store)[MOVIE_NFO_NAME]
    assert (row["action"], row["kind"], row["library_root"]) == ("create", "nfo", str(tmp_path / "lib"))
    assert row["size"] == (folder / MOVIE_NFO_NAME).stat().st_size


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_marks_patch_is_recorded_as_replace(store: OutputsStore, tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mp4"
    video.write_bytes(b"v")
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("<movie>\n  <rating>5</rating>\n</movie>\n", encoding="utf-8")
    with output_owner(metadata_id=8, number="ABC-123"):
        result = await patch_nfo_rating(
            video, rating=8.5, options=NfoConfig.model_validate({"backup_existing": False}), library_root=tmp_path
        )
    assert result.outcome.value == "changed"
    row = rows_by_name(store)["ABC-123.nfo"]
    assert (row["action"], row["kind"], row["metadata_id"]) == ("replace", "nfo", 8)
    assert store.content_of(row["id"]) == nfo.read_bytes()


def test_nfo_backup_rollback_goes_through_fsops_and_is_recorded(
    store: OutputsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """替换失败后把备份放回原名: 这一步经 fsops.move, 清单里 NFO 的当前行是 move_in (不停在备份时记的 move_out)."""
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("original", encoding="utf-8")
    real_replace = Path.replace

    def failing_replace(self: Path, target: Path | str) -> Path:
        if self.name.endswith(".tmp"):
            raise OSError("sharing violation")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError, match="sharing violation"):
        _write_nfo_bytes(nfo, b"new", backup=True, library_root=root)
    monkeypatch.undo()

    assert nfo.read_text(encoding="utf-8") == "original" and not (root / "a.nfo.bak").exists()
    rows = rows_by_name(store)
    assert rows["a.nfo"]["action"] == "move_in" and rows["a.nfo"]["library_root"] == str(root)
    assert rows["a.nfo.bak"]["action"] == "move_out"


def test_extra_backup_is_moved_back_when_the_replace_fails(
    store: OutputsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有 .bak 时现有 NFO 另存成额外备份; 之后替换失败, 额外备份也要挪回原名 (不能让 NFO 消失)."""
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("current user nfo", encoding="utf-8")
    (root / "a.nfo.bak").write_text("older", encoding="utf-8")
    real_replace = Path.replace

    def failing_replace(self: Path, target: Path | str) -> Path:
        if self.name.endswith(".tmp"):
            raise OSError("sharing violation")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    with pytest.raises(OSError, match="sharing violation"):
        _write_nfo_bytes(nfo, b"new", backup=True, library_root=root)
    monkeypatch.undo()

    assert nfo.read_text(encoding="utf-8") == "current user nfo"
    assert (root / "a.nfo.bak").read_text(encoding="utf-8") == "older"
    assert not list(root.glob("a.nfo.*.bak"))
