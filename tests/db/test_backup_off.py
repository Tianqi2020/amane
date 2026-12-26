"""(fork) 自动清理关着 (默认) 时只备份不删: 什么事都不移动、不删除任何备份, 也不提清理的事."""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.config.manager import ColdSettings, ConfigManager, HotSettings
from amane.db import backup_retention as br
from amane.db.sqlite_migrate import backup_sqlite_database

DAYS = 40


def _db(path: Path, reviews: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        for table, count in {"metadata": 50, "actors": 50, "media_files": 50, "reviews": reviews}.items():
            conn.execute(f"CREATE TABLE {table} (id INTEGER, number TEXT, name TEXT, path TEXT)")
            conn.executemany(f"INSERT INTO {table} (id, number) VALUES (?, ?)", [(i, f"N-{i}") for i in range(count)])
        conn.commit()


def _baks(data: Path) -> set[str]:
    return {p.relative_to(data).as_posix() for p in data.rglob("*.bak")}


def test_forty_days_with_cleanup_off_keep_every_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)
    data = tmp_path / "data"
    data.mkdir()
    config = ConfigManager(cold=ColdSettings(data_dir=data), hot=HotSettings())
    runner = backup_janitor.register_backup_cleanup(config)
    reports: list[br.LastRun] = []
    runner.listen(reports.append)
    runner.release()
    first_day = datetime.now(UTC) - timedelta(days=DAYS + 1)
    made: set[str] = set()
    try:
        for day in range(DAYS):
            when = first_day + timedelta(days=day)
            rows = 1000 if day < 5 else 500 if day == 5 else 970
            path = data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
            _db(path, rows)
            _db(data / "amane.db", rows)
            os.utime(path, (when.timestamp(), when.timestamp()))
            made.add(path.relative_to(data).as_posix())
            if day == 2:
                shutil.copytree(data, tmp_path / "old")
            if day == 10:  # 记录丢了
                for name in ("pins.json", "pins-copy.json", "cleanup-log.jsonl", "verified.json"):
                    (data / "backups" / name).unlink(missing_ok=True)
            if day in (12, 25):  # 旧拷贝合并覆盖回来
                shutil.copytree(tmp_path / "old", data, dirs_exist_ok=True)
            if day == 15:  # 用户自己挪走又改名
                first = min((data / "backups").glob("*.bak"))
                moved = data / "amane.db.renamed-20260101T000000Z.bak"
                made.discard(first.relative_to(data).as_posix())
                first.rename(moved)
                made.add(moved.name)
            if day == 30:  # 磁盘将满
                monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: 3 * 1024**3)
            if day in (3, 33):  # 升级前备份
                new = backup_sqlite_database(data / "amane.db", dest_dir=data / "backups", label="up")
                assert new is not None
                made.add(new.relative_to(data).as_posix())
            runner.request()
            runner.request(manual=True)
            assert runner.wait(60)
            assert made <= _baks(data), day
    finally:
        runner.stop()
        br.set_cleanup_runner(None)

    assert not list(data.rglob("*.sealed")) and not (data / "backups" / "trash").exists()
    assert reports == []
    listing = br.list_backups(data)
    assert {entry.name for entry in listing} == _baks(data)
    assert all(entry.checked is br.CheckState.OK for entry in listing if "renamed" not in entry.name)


@pytest.mark.asyncio
async def test_a_nearly_full_disk_is_reported_even_with_cleanup_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    _db(data / "amane.db", 10)
    _db(data / "backups" / "amane.db.pre-x-20260101T000000Z.bak", 10)
    hot = HotSettings.model_validate({"backup": {"enabled": False}})
    config = ConfigManager(cold=ColdSettings(data_dir=data), hot=hot)
    board = AlertBoard()

    monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: 0)
    await backup_janitor.run_daily_backup(config, None, board)  # pyright: ignore[reportArgumentType]

    (alert,) = board.items()
    assert alert.code == "database_backup_disk"
    assert alert.params["count"] == "1" and alert.params["size"].endswith("B")

    monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: 10**12)
    await backup_janitor.run_daily_backup(config, None, board)  # pyright: ignore[reportArgumentType]
    assert board.items() == []
