"""(fork, Q619) 页面能看到每日备份坏在哪、最后一份是什么时候的."""

from datetime import UTC, datetime
from pathlib import Path

from amane.db.backup_daily import backups_dir_problem, last_daily_backup


def test_last_backup_and_unusable_directory(tmp_path: Path) -> None:
    assert last_daily_backup(tmp_path) is None
    assert backups_dir_problem(tmp_path) is None
    (tmp_path / "backups").write_text("不是文件夹", encoding="utf-8")
    assert backups_dir_problem(tmp_path) == tmp_path / "backups"
    assert last_daily_backup(tmp_path) is None


def test_last_backup_is_the_newest_daily_one(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    for stamp in ("20260101T000000000000Z", "20260102T030000000000Z"):
        (root / f"amane.db.pre-migrate-daily-{stamp}.bak").write_bytes(b"x")
    (root / "amane.db.pre-migrate-abc-20260105T000000000000Z.bak").write_bytes(b"x")
    assert last_daily_backup(tmp_path, now=datetime(2026, 2, 1, tzinfo=UTC)) == datetime(2026, 1, 2, 3, tzinfo=UTC)
    assert backups_dir_problem(tmp_path) is None
