"""(fork) 第四次复审返工: 记录丢了就封存在场的备份, 钉住的改名后认得, 回收文件夹与残件."""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amane.db import backup_retention as br
from amane.db.backup_retention import RetentionPolicy, apply_retention, plan_retention
from amane.db.raw_archive import set_archive_dir
from amane.db.sqlite_migrate import backup_sqlite_database

FIRST = datetime(2026, 6, 1, 10, tzinfo=UTC)
POLICY = RetentionPolicy(max_total_gb=0)


@pytest.fixture(autouse=True)
def _old_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)
    monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: None)


def _rows(day: int) -> dict[str, int]:
    """第 4 天那份是唯一完整的: ``reviews`` 1000, 次日掉到 500, 之后补回 970."""
    return {"reviews": 1000 if day < 5 else 500 if day == 5 else 970, "wob": 1000 + day % 3}


class Folder:
    """一天一份备份; ``top`` 时放在数据目录顶层."""

    def __init__(self, data: Path, *, top: bool = False) -> None:
        self.data = data
        self.root = data / "backups"
        self.top = top
        self.made: dict[int, Path] = {}
        data.mkdir(parents=True, exist_ok=True)
        set_archive_dir(data / "archive")

    def build(self, path: Path, rows: dict[str, int]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            for table, count in {"metadata": 50, "actors": 50, "media_files": 50, **rows}.items():
                conn.execute(f"CREATE TABLE {table} (id INTEGER, number TEXT, name TEXT, path TEXT)")
                conn.executemany(f"INSERT INTO {table} (id, number, name, path) VALUES (?, ?, ?, ?)",
                                 [(i, f"N-{i}", f"a{i}", f"p{i}") for i in range(count)])  # fmt: skip
            conn.commit()

    def add(self, day: int, rows: dict[str, int] | None = None) -> Path:
        when = FIRST + timedelta(days=day)
        folder = self.data if self.top else self.root
        path = folder / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        self.build(path, rows or _rows(day))
        os.utime(path, (when.timestamp(), when.timestamp()))
        self.build(self.data / "amane.db", rows or _rows(day))
        self.made[day] = path
        return path

    def clean(self, day: int, policy: RetentionPolicy = POLICY) -> br.RetentionResult:
        return apply_retention(self.data, policy, now=FIRST + timedelta(days=day, hours=1), tz=UTC)

    def plan(self, day: int, policy: RetentionPolicy = POLICY) -> br.RetentionPlan:
        return plan_retention(self.data, policy, now=FIRST + timedelta(days=day, hours=1), tz=UTC)

    def run(self, first: int, last: int, rows: dict[str, int] | None = None) -> list[br.RetentionResult]:
        results = []
        for day in range(first, last):
            self.add(day, rows)
            results.append(self.clean(day))
        return results


@pytest.fixture
def folder(tmp_path: Path):
    yield Folder(tmp_path / "data")
    set_archive_dir(None)


def _codes(result: br.RetentionResult | br.RetentionPlan) -> set[br.WarningCode]:
    return {w.code for w in result.warnings}


# ==================== 严重 2: 整个 backups 文件夹没了 ====================


@pytest.mark.parametrize("sidecars", [True, False])
def test_removing_the_whole_backups_folder_is_not_a_first_run(folder: Folder, sidecars: bool) -> None:
    folder.top = True
    folder.run(0, 30)
    full = folder.made[4]
    assert full.is_file()
    if not sidecars:  # 只剩 .bak 本身: 靠数据目录顶层的记号
        for side in folder.data.glob("*.bak.*"):
            side.unlink()
    shutil.rmtree(folder.root)

    results = folder.run(30, 50)

    assert full.is_file()
    assert br.WarningCode.RECORDS_DAMAGED in _codes(results[0])


def test_old_backups_without_any_trace_are_a_first_run(folder: Folder) -> None:
    folder.top = True
    for day in range(20):
        folder.add(day, {})

    result = folder.clean(19)

    assert result.deleted and br.WarningCode.RECORDS_DAMAGED not in _codes(result)


def test_first_startup_backup_of_another_database_is_still_a_first_run(folder: Folder) -> None:
    folder.top = True
    for day in range(20):
        folder.add(day, {})
    with closing(sqlite3.connect(folder.data / "sources.db")) as conn:
        conn.execute("CREATE TABLE snapshots (x)")
        conn.commit()

    assert backup_sqlite_database(folder.data / "sources.db", label="abc") is not None
    result = folder.clean(19)

    assert result.deleted and br.WarningCode.RECORDS_DAMAGED not in _codes(result)
