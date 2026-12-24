"""(fork) 审核意见第 8 份的验收: 按条目比、清空日志类表、字段清空、人工数据小文件、每日备份、表归类."""

from __future__ import annotations

import gzip
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import SQLModel

from amane.db import backup_manual, repository  # noqa: F401
from amane.db import backup_retention as br
from amane.db.backup_daily import daily_backup
from amane.db.backup_entries import load_entries, save_entries
from amane.db.backup_judge import NOISE_TABLES
from amane.db.backup_retention import RetentionPolicy, apply_retention, plan_retention
from amane.db.raw_archive import set_archive_dir
from amane.db.removal_log import record_removal

FIRST = datetime(2026, 6, 1, 10, tzinfo=UTC)
POLICY = RetentionPolicy(max_total_gb=0)


@pytest.fixture(autouse=True)
def _old_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)


class Library:
    """一天一份备份、清一次; 表的内容由 ``rows`` 给."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.day = 0
        self.made: list[Path] = []

    def build(self, path: Path, films: range | list[int], actors: int = 100, **extra: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE metadata (id INTEGER, number TEXT, title TEXT)")
            conn.executemany("INSERT INTO metadata VALUES (?, ?, 't')", [(i, f"N-{i}") for i in films])
            conn.execute("CREATE TABLE actors (id INTEGER, name TEXT, overview TEXT)")
            text = "" if extra.pop("no_overview", 0) else "x"
            conn.executemany("INSERT INTO actors VALUES (?, ?, ?)", [(i, f"a{i}", text) for i in range(actors)])
            for name, count in extra.items():
                conn.execute(f"CREATE TABLE {name} (x)")
                conn.executemany(f"INSERT INTO {name} VALUES (?)", [(i,) for i in range(count)])
            conn.commit()

    def add(self, films: range | list[int], actors: int = 100, **extra: int) -> br.RetentionResult:
        when = FIRST + timedelta(days=self.day)
        path = self.data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        self.build(path, films, actors, **extra)
        save_entries(path)
        import os

        os.utime(path, (when.timestamp(), when.timestamp()))
        self.build(self.data / "amane.db", films, actors, **extra)
        self.made.append(path)
        self.day += 1
        return apply_retention(self.data, POLICY, now=when + timedelta(hours=1), tz=UTC)

    def plan(self) -> br.RetentionPlan:
        return plan_retention(self.data, POLICY, now=FIRST + timedelta(days=self.day), tz=UTC)

    def films_kept(self) -> set[int]:
        found: set[int] = set()
        for path in self.made:
            entries = load_entries(path) if path.is_file() else None
            found |= {int(n[2:]) for n in (entries or {}).get("metadata", {})}
        return found


@pytest.fixture
def library(tmp_path: Path):
    data = tmp_path / "data"
    set_archive_dir(data / "archive")
    yield Library(data)
    set_archive_dir(None)


def _warned(result: br.RetentionResult) -> set[str]:
    return {w.table for w in result.warnings if w.code is br.WarningCode.DROPPED and w.table}


@pytest.mark.parametrize("table", ["purge_log", "fetch_attempts", "rescue_failures"])
def test_emptied_append_only_tables_warn_and_pin(library: Library, table: str) -> None:
    for _ in range(4):
        library.add(range(100), **{table: 50})
    result = library.add(range(100), **{table: 0})

    assert table in _warned(result)
    assert any(table in pin.tables for pin in library.plan().pins.values())


def test_losing_twenty_and_adding_twenty_every_day(library: Library) -> None:
    library.add(range(1000))
    result = library.add(range(20, 1020))

    assert "metadata~lost" in _warned(result)
    assert library.made[0].is_file()
    for day in range(2, 31):
        library.add(range(20 * day, 1000 + 20 * day))
    assert library.films_kept() >= set(range(20 * 30 + 1000 - 20))


def test_a_single_lost_film_is_kept_quietly(library: Library) -> None:
    library.add(range(100))
    for _ in range(12):
        result = library.add(range(1, 101))

    assert _warned(result) == set()
    assert 0 in library.films_kept()


def test_deleting_and_merging_on_purpose_is_not_reported(library: Library) -> None:
    library.add(range(200))
    for film in range(30):
        record_removal("metadata", f"N-{film}")
    for actor in range(95, 100):
        record_removal("actors", actor)
    result = library.add(range(30, 200), actors=95)

    assert not {t for t in _warned(result) if "~" in t}
    assert library.plan().pins == {}


def test_emptied_actor_overviews_warn_and_pin(library: Library) -> None:
    for _ in range(4):
        library.add(range(100))
    result = library.add(range(100), no_overview=1)

    assert "actors#overview" in _warned(result)


def test_manual_data_is_exported_once_and_can_be_read_back(tmp_path: Path) -> None:
    database = tmp_path / "amane.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE libraries (name TEXT, cookie TEXT)")
        conn.executemany("INSERT INTO libraries VALUES (?, 'secret-value')", [("a",), ("b",), ("c",)])
        conn.execute("CREATE TABLE feeds (url TEXT)")
        conn.execute("INSERT INTO feeds VALUES ('https://u:pw@host/rss?passkey=abc&page=1')")
        conn.execute("CREATE TABLE user_tags (name TEXT)")
        conn.executemany("INSERT INTO user_tags VALUES (?)", [(f"t{i}",) for i in range(10)])
        conn.commit()
    dest = tmp_path / "backups"
    old = backup_manual.export_manual(database, dest, now=FIRST)
    assert old is not None
    assert backup_manual.export_manual(database, dest, now=FIRST + timedelta(days=1)) is None
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("DELETE FROM libraries WHERE name = 'c'")
        conn.execute("DELETE FROM user_tags WHERE name IN ('t1', 't2')")
        conn.commit()

    new = backup_manual.export_manual(database, dest, now=FIRST + timedelta(days=2))

    saved = json.loads(gzip.decompress(old.read_bytes()))
    assert {r["name"] for r in saved["libraries"]} == {"a", "b", "c"}
    assert len(saved["user_tags"]) == 10
    text = gzip.decompress(old.read_bytes()).decode()
    assert not any(secret in text for secret in ("secret-value", "passkey=abc", "pw@"))
    assert new is not None
    backup_manual.export_manual(database, dest, now=FIRST + timedelta(days=400))
    assert not old.exists() and new.exists()


def test_every_table_of_the_main_database_is_classified() -> None:
    cleared = set(NOISE_TABLES["amane.db"])
    manual = {*backup_manual.WHOLE, *backup_manual.PARTIAL}
    other = set(backup_manual.OTHER)
    tables = set(SQLModel.metadata.tables)

    assert tables - cleared - manual - other == set(), "新表要归类: 程序会清空 / 人工数据 / 其他"
    assert not (cleared & manual or cleared & other or manual & other)


def test_daily_backup(tmp_path: Path) -> None:
    database = tmp_path / "amane.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()

    assert daily_backup(tmp_path, busy=True, now=FIRST) == "busy"
    assert daily_backup(tmp_path, busy=False, now=FIRST) == "made"
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(hours=2)) == "not_due"
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(days=2)) == "unchanged"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(days=3)) == "made"
    assert len(list((tmp_path / "backups").glob("*.bak"))) == 2


def test_actor_whose_name_became_an_alias_was_merged(library: Library) -> None:
    library.add(range(100))
    path = library.data / "amane.db"
    library.add(range(100), actors=99)
    assert any("actors~lost" in pin.tables for pin in library.plan().pins.values())
    (library.data / "backups" / "pins.json").unlink()
    (library.data / "backups" / "cleanup-log.jsonl").unlink()
    (library.data / "backups" / "last-run.json").unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE actor_aliases (name TEXT)")
        conn.execute("INSERT INTO actor_aliases VALUES ('a99')")
        conn.commit()

    assert library.plan().pins == {}
