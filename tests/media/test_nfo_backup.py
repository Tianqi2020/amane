"""NFO 备份与还原的磁盘边界: 目标不是普通文件时不改名, 还原失败按失败归类."""

from pathlib import Path

import pytest

from amane.media.nfo_backup import NfoBackupOutcome, RestoreOutcome, backup_existing_nfo, restore_nfo_backup


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("missing", NfoBackupOutcome.NONE),
        # 同名目录不是 NFO, 不能被改名成备份.
        ("dir", NfoBackupOutcome.NONE),
        ("file", NfoBackupOutcome.BACKED_UP),
    ],
)
@pytest.mark.asyncio
async def test_backup_existing_nfo(tmp_path: Path, setup: str, expected: NfoBackupOutcome) -> None:
    nfo = tmp_path / "ABC-123.nfo"
    if setup == "dir":
        nfo.mkdir()
    elif setup == "file":
        nfo.write_text("原件", encoding="utf-8")
    assert await backup_existing_nfo(nfo) is expected
    assert (tmp_path / "ABC-123.nfo.bak").exists() is (expected is NfoBackupOutcome.BACKED_UP)


@pytest.mark.asyncio
async def test_restore_fails_when_target_is_directory(tmp_path: Path) -> None:
    (tmp_path / "ABC-123.nfo").mkdir()
    (tmp_path / "ABC-123.nfo.bak").write_text("原件", encoding="utf-8")
    assert await restore_nfo_backup(tmp_path / "ABC-123.mp4") is RestoreOutcome.FAILED
    assert (tmp_path / "ABC-123.nfo.bak").read_text(encoding="utf-8") == "原件"


@pytest.mark.asyncio
async def test_restore_missing_directory(tmp_path: Path) -> None:
    assert await restore_nfo_backup(tmp_path / "gone" / "ABC-123.mp4") is RestoreOutcome.NO_BACKUP
