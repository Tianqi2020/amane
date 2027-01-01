"""(fork) 整理时 NFO 写失败: 记失败、原 NFO 放回、不留半份."""

import errno
import stat
from pathlib import Path

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import MediaFile, Metadata
from amane.handlers.file import execute_file_operations
from amane.media import ResourceStore
from amane.organize import MoveMode, PlaceOutcome, ResolvedPaths
from amane.parsing import parse_file_info
from amane.utils.path import path_key
from amane.write_errors import DENIED, DISK_FULL, OFFLINE, disk_reason


def _paths(base: Path) -> ResolvedPaths:
    folder = base / "TEST-001"
    return ResolvedPaths(
        video=folder / "TEST-001.mp4",
        thumb=folder / "thumb.jpg",
        poster=folder / "poster.jpg",
        fanart=folder / "fanart.jpg",
        extrafanart_dir=folder / "extrafanart",
        nfo=folder / "TEST-001.nfo",
        trailer=folder / "trailer.mp4",
    )


async def _organize(store: ResourceStore, paths: ResolvedPaths, *, backup: bool = True):
    return await execute_file_operations(
        media_file=MediaFile(path=str(paths.video), path_key=path_key(paths.video), library_id=1),
        metadata=Metadata(number="TEST-001", title="新标题"),
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=store,
        file_info=parse_file_info(paths.video),
        download_images=False,
        config=HotSettings(nfo=NfoConfig(backup_existing=backup)),
    )


def _disk_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """写 NFO 时写到一半盘满."""
    real = Path.write_text

    def write_text(self: Path, data: str, *args: object, **kwargs: object) -> int:
        if ".nfo" in self.name:
            real(self, data[:10], encoding="utf-8")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, data, encoding="utf-8")

    monkeypatch.setattr(Path, "write_text", write_text)


@pytest.mark.asyncio
@pytest.mark.parametrize("backup", [True, False], ids=["backup", "overwrite"])
async def test_nfo_write_failure_keeps_old_nfo(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup: bool
) -> None:
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    paths.nfo.write_bytes(b"<movie>old</movie>")
    _disk_full(monkeypatch)

    result = await _organize(resource_store, paths, backup=backup)

    assert result.outcome is PlaceOutcome.FAILED
    assert result.dest == paths.video
    assert result.error is not None
    assert DISK_FULL in result.error
    assert paths.nfo.read_bytes() == b"<movie>old</movie>"
    assert sorted(p.name for p in paths.nfo.parent.iterdir()) == ["TEST-001.mp4", "TEST-001.nfo"]


@pytest.mark.asyncio
async def test_nfo_render_error_is_told_apart(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")

    def broken(*_args: object, **_kwargs: object) -> str:
        raise ValueError("bad template")

    monkeypatch.setattr("amane.media.nfo.render_nfo_text", broken)
    result = await _organize(resource_store, paths)

    assert result.outcome is PlaceOutcome.FAILED
    assert result.error is not None
    assert "内容生成出错" in result.error
    assert not paths.nfo.exists()


@pytest.mark.asyncio
async def test_unreadable_old_nfo_is_not_overwritten(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    paths.nfo.write_bytes(b"<movie>old</movie>")
    real = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self == paths.nfo:
            raise PermissionError(errno.EACCES, "denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    result = await _organize(resource_store, paths)

    assert result.outcome is PlaceOutcome.FAILED
    monkeypatch.undo()
    assert paths.nfo.read_bytes() == b"<movie>old</movie>"


@pytest.mark.asyncio
@pytest.mark.parametrize("backup", [True, False], ids=["backup", "overwrite"])
async def test_read_only_nfo_is_neither_renamed_nor_overwritten(
    resource_store: ResourceStore, tmp_path: Path, backup: bool
) -> None:
    """(Q607) 整理写 NFO 也守只读: 记失败并说明原因, 原 NFO 不改名、内容不变, 视频留在原处."""
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    paths.nfo.write_bytes(b"<movie>old</movie>")
    paths.nfo.chmod(stat.S_IREAD)
    try:
        result = await _organize(resource_store, paths, backup=backup)

        assert result.outcome is PlaceOutcome.FAILED
        assert result.error is not None and "只读" in result.error
        assert paths.nfo.read_bytes() == b"<movie>old</movie>"
        assert sorted(p.name for p in paths.nfo.parent.iterdir()) == ["TEST-001.mp4", "TEST-001.nfo"]
    finally:
        paths.nfo.chmod(stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.asyncio
async def test_nfo_written_normally_without_leftovers(resource_store: ResourceStore, tmp_path: Path) -> None:
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")

    result = await _organize(resource_store, paths)

    assert result.outcome is PlaceOutcome.PLACED
    assert "新标题" in paths.nfo.read_text(encoding="utf-8")
    assert sorted(p.name for p in paths.nfo.parent.iterdir()) == ["TEST-001.mp4", "TEST-001.nfo"]


@pytest.mark.parametrize(
    ("code", "reason"),
    [(errno.ENOSPC, DISK_FULL), (errno.EACCES, DENIED), (errno.ENETUNREACH, OFFLINE)],
)
def test_disk_reason(code: int, reason: str) -> None:
    error = OSError(code, "x")
    assert (disk_reason(error) or "").startswith(reason)
    assert disk_reason(ValueError("x")) is None
