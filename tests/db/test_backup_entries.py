"""(fork) 备份与清理: 按条目比、清空日志类表、字段清空、人工数据小文件、每日备份、表归类."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import shutil
import sqlite3
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import SQLModel

from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.config import HotSettings
from amane.config.manager import ColdSettings, ConfigManager
from amane.db import backup_daily, backup_manual, backup_state, backup_trash, repository  # noqa: F401
from amane.db import backup_retention as br
from amane.db.backup_daily import daily_backup
from amane.db.backup_entries import Removals, entry_key, export_lost, load_entries, lost_pins, save_entries, sidecar
from amane.db.backup_judge import NOISE_TABLES
from amane.db.backup_retention import RetentionPolicy, apply_retention, plan_retention
from amane.db.raw_archive import set_archive_dir
from amane.db.removal_log import record_removal
from amane.db.sqlite_migrate import backup_sqlite_database

FIRST = datetime(2026, 6, 1, 10, tzinfo=UTC)
POLICY = RetentionPolicy(max_total_gb=0)


@pytest.fixture(autouse=True)
def _old_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)
    monkeypatch.setattr(br.backup_trash, "free_bytes", lambda _folder: None)


class Library:
    """一天一份备份、清一次; 表的内容由 ``rows`` 给."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.day = 0
        self.made: list[Path] = []
        self.after_build: Callable[[Path], None] | None = None

    def build(self, path: Path, films: range | list[int], actors: int = 100, **extra: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode=MEMORY")  # (fork) 造测试库不落盘: Windows CI 上每次提交刷盘几十毫秒
            conn.execute("PRAGMA synchronous=OFF")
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
        if self.after_build:
            self.after_build(path)
        save_entries(path)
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
    br.ensure_records(data)  # 清单不是走 finish_backup 写的: 先建好状态, 否则算记录丢了, 一直不清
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
        record_removal("actors", entry_key(actor, ""))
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
    tables = {t for t in SQLModel.metadata.tables if not t.startswith("_")}  # 下划线开头的是别的测试临时建的

    assert tables - cleared - manual - other == set(), "新表要归类: 程序会清空 / 人工数据 / 其他"
    assert not (cleared & manual or cleared & other or manual & other)


def test_daily_backup(tmp_path: Path) -> None:
    database = tmp_path / "amane.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()

    assert daily_backup(tmp_path, busy=True, now=FIRST) == "made", "一份备份都没有时不等任务"
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(hours=2)) == "not_due"
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(days=2)) == "unchanged"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    assert daily_backup(tmp_path, busy=False, now=FIRST + timedelta(days=3)) == "made"
    assert len(list((tmp_path / "backups").glob("*.bak"))) == 2


def test_same_name_as_another_persons_alias_is_still_lost(library: Library) -> None:
    library.add(range(100))
    result = _add_with_merge(library, alias_of=None)
    assert any("actors~lost" in pin.tables for pin in library.plan().pins.values()), result


def test_merge_record_explains_a_missing_actor(library: Library) -> None:
    library.add(range(100))
    _add_with_merge(library, alias_of="record")
    assert library.plan().pins == {}


def _add_with_merge(library: Library, alias_of: str | None) -> br.RetentionResult:
    """第二天: 演员 99 不见了; 别人多了同名别名, ``alias_of`` 给 ``record`` 时另有合并记录."""

    def extra(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE actor_aliases (actor_id INTEGER, name TEXT)")
            conn.execute("INSERT INTO actor_aliases VALUES (1, 'a99')")
            if alias_of == "record":
                conn.execute("CREATE TABLE facet_dedup_reviews (kind, status, names, decided_canonical, decided_at)")
                conn.execute(
                    "INSERT INTO facet_dedup_reviews VALUES ('ACTOR', 'MERGED', ?, 'a1', '2026-06-02 09:00:00')",
                    (json.dumps(["a1", "a99"]),),
                )
            conn.commit()

    library.after_build = extra
    return library.add(range(100), actors=99)


def test_reissued_id_is_not_the_same_actor(tmp_path: Path) -> None:
    def build(name: str, created: str, actor: str) -> Path:
        path = tmp_path / name
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE actors (id INTEGER, name TEXT, created_at TEXT)")
            conn.executemany(
                "INSERT INTO actors VALUES (?, ?, ?)", [(1, "a", "2026-01-01 00:00:00"), (2, actor, created)]
            )
            conn.commit()
        save_entries(path)
        return path

    old = build("old.bak", "2026-01-01 00:00:00", "gone")
    new = build("new.bak", "2026-02-02 00:00:00", "newcomer")
    backups = [
        ("old", FIRST, load_entries(old) or {}),
        ("new", FIRST + timedelta(days=1), load_entries(new) or {}),
    ]

    pins = lost_pins(backups, Removals(), {})

    assert pins["old"].items == ("gone",)
    target = export_lost(old, ["2@2026-01-01 00:00:00"], tmp_path / "keep")
    assert target is not None
    assert json.loads(gzip.decompress(target.read_bytes()))["actors"][0]["name"] == "gone"


def test_other_databases_are_trimmed_before_the_main_one() -> None:
    items = [
        br.BackupItem(db, Path(f"{db}-{day}"), FIRST + timedelta(days=day), 10)
        for db in ("amane.db", "sources.db")
        for day in range(8)
    ]
    policy = RetentionPolicy(keep_days=8, keep_weeks=0, max_total_gb=110 / 1024**3)

    kept = br.select_keep(items, policy, UTC, trim_main=False).keep

    assert sum(str(p).startswith("amane.db") for p in kept) == 8
    assert sum(str(p).startswith("sources.db") for p in kept) == 3


# ---- 记录对不上就停 ----

FILES = (*backup_state.STATE_FILES, backup_state.LOG_FILE)
DAMAGE: dict[str, Callable[[Path], object]] = {
    "ok": lambda _path: None,
    "gone": Path.unlink,
    "empty": lambda path: path.write_bytes(b""),
    "zeros": lambda path: path.write_bytes(bytes(len(path.read_bytes()))),
    "cut": lambda path: path.write_bytes(path.read_bytes()[: len(path.read_bytes()) // 2]),
    "bad-line": lambda path: path.write_bytes(path.read_bytes().replace(b'"', b"\0", 3)),
}
ONLY = RetentionPolicy(keep_last=1, keep_days=0, keep_weeks=0, max_total_gb=0)


def _rows(path: Path, **tables: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        for name, count in tables.items():
            conn.execute(f"CREATE TABLE {name} (x)")
            conn.executemany(f"INSERT INTO {name} VALUES (?)", [(i,) for i in range(count)])
        conn.commit()


def _dated(data: Path, day: int, **tables: int) -> Path:
    when = FIRST + timedelta(days=day)
    path = data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
    _rows(path, **tables)
    os.utime(path, (when.timestamp(), when.timestamp()))
    _rows(data / "amane.db", **tables)
    return path


def _clean_on(data: Path, day: int, policy: RetentionPolicy = ONLY) -> br.RetentionResult:
    return apply_retention(data, policy, now=FIRST + timedelta(days=day, hours=1), tz=UTC)


@pytest.fixture(scope="module")
def dipped(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """第 4 天 reviews 100 → 50, 次日回到 97; 第 3 天那份是唯一完整的. 清到第 8 天."""
    data = tmp_path_factory.mktemp("dipped") / "data"
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(br, "_birth_seconds", lambda _st: None)
        for day in range(9):
            _dated(data, day, metadata=10, reviews=100 if day < 4 else 50 if day == 4 else 97)
            _clean_on(data, day)
    return data


@pytest.mark.parametrize("log", DAMAGE)
@pytest.mark.parametrize("copy", DAMAGE)
def test_whatever_is_damaged_the_only_complete_backup_stays(dipped: Path, tmp_path: Path, log: str, copy: str) -> None:
    whole = next(p.name for p in (dipped / "backups").glob("*.bak") if "20260604" in p.name)
    for pins in DAMAGE:
        data = tmp_path / pins
        shutil.copytree(dipped, data)
        broken = dict(zip(FILES, (pins, copy, log), strict=True))
        for name, kind in broken.items():
            DAMAGE[kind](data / "backups" / name)
        damaged = {name for name, kind in broken.items() if kind != "ok"}
        _dated(data, 9, metadata=10, reviews=97)

        first = _clean_on(data, 9)

        told = {w.target for w in first.warnings if w.code is br.WarningCode.RECORDS_DAMAGED}
        assert told == damaged, broken
        assert bool(first.deleted) is not bool(damaged), broken
        _dated(data, 10, metadata=10, reviews=97)
        later = _clean_on(data, 10)
        assert (data / "backups" / whole).is_file(), broken
        lost = "ok" not in (pins, copy)
        assert (br.WarningCode.SEALED in {w.code for w in later.warnings}) is lost, broken
        assert bool(later.deleted) is not lost, "补齐了就恢复清理; 两份都没了就封存, 新做的还不足 3 份不清"


def test_with_every_record_lost_the_fullest_backup_is_sealed(dipped: Path, tmp_path: Path) -> None:
    data = tmp_path / "data"
    shutil.copytree(dipped, data)
    for name in FILES:
        (data / "backups" / name).unlink()

    for day in range(9, 20):
        _dated(data, day, metadata=10, reviews=97)
        _clean_on(data, day)

    assert list((data / "backups").glob("*20260604*.bak"))


def test_highest_row_counts_survive_a_lost_pin_file(tmp_path: Path) -> None:
    data = tmp_path / "data"
    for day in range(30):
        _dated(data, day, metadata=10, series=1000 - day)
        _clean_on(data, day)
    (data / "backups" / br.PINS_FILE).unlink()

    _dated(data, 30, metadata=10, series=970)
    paused = _clean_on(data, 30)

    assert paused.deleted == []
    state = backup_state.load_state(data / "backups", started=True)
    assert state.damaged == () and state.highs["amane.db"]["series"].count == 1000


def test_state_that_cannot_be_read_right_now_is_not_overwritten(
    dipped: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    shutil.copytree(dipped, data)
    before = {name: (data / "backups" / name).read_bytes() for name in backup_state.STATE_FILES}
    real = Path.read_bytes

    def locked(self: Path) -> bytes:
        if self.name in backup_state.STATE_FILES:
            raise PermissionError("in use")
        return real(self)

    _dated(data, 9, metadata=10, reviews=97)
    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", locked)
        assert _clean_on(data, 9).deleted == []

    assert {name: (data / "backups" / name).read_bytes() for name in backup_state.STATE_FILES} == before


def test_first_run_beside_older_backups_is_not_taken_for_lost_records(tmp_path: Path) -> None:
    data = tmp_path / "data"
    for day in range(6):
        _dated(data, day, metadata=10)
    path = backup_sqlite_database(data / "amane.db", dest_dir=data / "backups", label="t")
    assert path is not None and br.manifest_path(path).is_file()

    assert _clean_on(data, 5).deleted != []


# ---- 按条目比 ----


def test_first_cleanup_of_a_pile_of_old_backups_finds_films_lost_long_ago(library: Library) -> None:
    """不是每天清一次一路比过来的: 第一次清理就面对一堆, 中间丢的也要认得出."""
    for day in range(6):
        when = FIRST + timedelta(days=day)
        path = library.data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        library.build(path, range(100) if day < 2 else range(1, 101))
        os.utime(path, (when.timestamp(), when.timestamp()))
        library.made.append(path)
    library.build(library.data / "amane.db", range(1, 101))

    apply_retention(library.data, ONLY, now=FIRST + timedelta(days=6), tz=UTC)

    assert 0 in library.films_kept()


def test_film_table_gone_altogether_is_pinned(library: Library) -> None:
    for _ in range(4):
        library.add(range(100))

    def drop(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE metadata")
            conn.commit()

    library.after_build = drop
    result = library.add(range(100))

    assert "metadata" in _warned(result)
    assert any("metadata" in pin.tables for pin in library.plan().pins.values())


def test_backup_without_a_list_falls_back_to_row_counts(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    """有一份的清单写不出来: 按条目比不到它, 就照行数比 (少 5% 以上)."""

    def refuse(_path: Path) -> None:
        raise OSError(28, "No space left on device")

    library.add(range(100))
    sidecar(library.made[0]).unlink()
    monkeypatch.setattr(br, "save_entries", refuse)

    result = library.add(range(10, 100))

    assert "metadata" in _warned(result)
    assert [name for name, pin in library.plan().pins.items() if "metadata" in pin.tables] == [
        library.made[0].relative_to(library.data).as_posix()
    ]


def _record_at(library: Library, day: float, table: str, *identities: str) -> None:
    """那一天记下的删除."""
    archive = library.data / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    at = (FIRST + timedelta(days=day)).isoformat()
    with (archive / "removed-202606.jsonl").open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps({"table": table, "identity": i, "time": at}) + "\n" for i in identities)


@pytest.mark.parametrize(("left", "pinned"), [(100, True), (0, True), (600, False)])
def test_bulk_deletion_on_record_is_still_pinned(library: Library, left: int, pinned: bool) -> None:
    for _ in range(4):
        library.add(range(1000))
    _record_at(library, 3.5, "metadata", *(f"N-{i}" for i in range(left, 1000)))

    result = library.add(range(left))

    told = [w for w in result.warnings if w.code is br.WarningCode.DROPPED and w.table == "metadata"]
    assert [(w.before, w.after, w.recorded) for w in told] == ([(1000, left, 1000 - left)] if pinned else [])
    for _ in range(26):
        library.add(range(left))
    assert {t for pin in library.plan().pins.values() for t in pin.tables} == ({"metadata"} if pinned else set())
    assert (library.films_kept() == set(range(1000))) is pinned


def test_film_deleted_then_added_back_is_missed_when_lost_again(library: Library) -> None:
    library.add(range(100))
    _record_at(library, 0.5, "metadata", "N-0")
    library.add(range(1, 100))
    for _ in range(3):
        library.add(range(100))
    for _ in range(26):
        library.add(range(1, 100))

    assert 0 in library.films_kept()


def test_actor_sharing_the_name_of_someone_merged_earlier_is_still_lost(library: Library) -> None:
    def merged_long_ago(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE facet_dedup_reviews (kind, status, names, decided_canonical, decided_at)")
            conn.execute(
                "INSERT INTO facet_dedup_reviews VALUES ('ACTOR', 'MERGED', ?, 'a1', '2026-05-01 00:00:00')",
                (json.dumps(["a1", "a99"]),),
            )
            conn.commit()

    library.after_build = merged_long_ago
    library.add(range(100))
    library.add(range(100), actors=99)

    assert any(pin.items == ("a99",) for pin in library.plan().pins.values())


def test_newcomers_taking_over_the_ids_of_lost_actors(library: Library) -> None:
    """每天丢最新的 20 位、加 20 位, 编号被新人接着用."""

    names: list[tuple[int, str, str]] = [(i, f"p{i}", "2026-01-01 00:00:00") for i in range(100)]
    lost: list[str] = []

    def actors(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE actors")
            conn.execute("CREATE TABLE actors (id INTEGER, name TEXT, created_at TEXT)")
            conn.executemany("INSERT INTO actors VALUES (?, ?, ?)", names)
            conn.commit()

    library.after_build = actors
    library.add(range(10))
    for day in range(1, 11):
        lost += [name for _, name, _ in names[-20:]]
        at = f"{FIRST + timedelta(days=day):%Y-%m-%d} 09:00:00"
        names = names[:-20] + [(80 + i, f"p{100 + day * 20 + i}", at) for i in range(20)]
        result = library.add(range(10))
        assert "actors~lost" in _warned(result)

    kept: set[str] = set()
    for path in library.made:
        kept |= set(((load_entries(path) if path.is_file() else None) or {}).get("actors", {}).values())
    assert set(lost) <= kept


# ---- 旁边的小文件写坏 ----


def _middle(data: bytes) -> bytes:
    return data[: len(data) // 3] + bytes(len(data) // 3) + data[2 * len(data) // 3 :]


BROKEN: dict[str, Callable[[bytes], bytes]] = {
    "empty": lambda _data: b"",
    "zeros": lambda data: bytes(len(data)),
    "half": lambda data: data[: len(data) // 2],
    "middle": _middle,
}


@pytest.mark.parametrize("how", BROKEN)
def test_broken_manual_file_does_not_stop_the_backup(tmp_path: Path, how: str) -> None:
    _rows(tmp_path / "amane.db", metadata=1, user_tags=500)
    first = backup_sqlite_database(tmp_path / "amane.db", dest_dir=tmp_path / "backups", label="t")
    (old,) = (tmp_path / "backups").glob("manual-*.json.gz")
    old.write_bytes(BROKEN[how](old.read_bytes()))

    second = backup_sqlite_database(tmp_path / "amane.db", dest_dir=tmp_path / "backups", label="t")

    assert first is not None and second is not None and second.is_file()
    fresh = [p for p in (tmp_path / "backups").glob("manual-*.json.gz") if p != old]
    assert len(json.loads(gzip.decompress(fresh[0].read_bytes()))["user_tags"]) == 500


@pytest.mark.parametrize("how", BROKEN)
def test_broken_entry_list_is_read_again_from_the_backup(library: Library, how: str) -> None:
    for _ in range(3):
        library.add(range(300))
    side = sidecar(library.made[1])
    side.write_bytes(BROKEN[how](side.read_bytes()))

    library.add(range(300))

    entries = load_entries(library.made[1])
    assert entries is not None and len(entries["metadata"]) == 300


# ---- 人工数据小文件 ----


def test_lost_actor_files_do_not_make_manual_data_look_changed(tmp_path: Path) -> None:
    _rows(tmp_path / "amane.db", user_tags=3)
    dest = tmp_path / "backups"
    assert backup_manual.export_manual(tmp_path / "amane.db", dest, now=FIRST) is not None
    lost = dest / "manual-lost-0123456789ab.json.gz"
    lost.write_bytes(gzip.compress(b"{}"))
    os.utime(lost, (FIRST.timestamp(), FIRST.timestamp()))

    assert backup_manual.export_manual(tmp_path / "amane.db", dest, now=FIRST + timedelta(days=1)) is None
    assert lost.is_file()
    backup_manual.export_manual(tmp_path / "amane.db", dest, now=FIRST + timedelta(days=366))
    assert not lost.exists() and len(list(dest.glob("manual-*"))) == 1


def test_manual_rows_say_which_film_and_keep_plain_keys(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "amane.db")) as conn:
        conn.execute("CREATE TABLE metadata (id INTEGER, number TEXT, user_rating REAL, user_locked_fields TEXT)")
        conn.execute("INSERT INTO metadata VALUES (5, 'N-5', NULL, '[]')")
        conn.execute("CREATE TABLE actors (id INTEGER, name TEXT, locked_fields TEXT)")
        conn.execute("INSERT INTO actors VALUES (7, 'a7', '[]')")
        for table, column in (("metadata_user_tags", "metadata_id"), ("actor_user_tags", "actor_id")):
            conn.execute(f"CREATE TABLE {table} ({column} INTEGER, user_tag_id INTEGER)")
        conn.execute("INSERT INTO metadata_user_tags VALUES (5, 1)")
        conn.execute("INSERT INTO actor_user_tags VALUES (7, 1)")
        conn.execute("CREATE TABLE facet_rules (source_key TEXT, api_key TEXT)")
        conn.execute("INSERT INTO facet_rules VALUES ('plain', 'hidden')")
        conn.commit()

    saved = backup_manual.collect(tmp_path / "amane.db")

    assert saved["metadata_user_tags"][0]["metadata_number"] == "N-5"
    assert saved["actor_user_tags"][0]["actor_name"] == "a7"
    assert saved["facet_rules"] == [{"source_key": "plain", "api_key": ""}]


@pytest.mark.parametrize(
    ("table", "url", "saved"),
    [
        ("feeds", "https://u:pw@h.example/rss?passkey=AAA1&page=2", "https://h.example/rss?passkey=&page="),
        ("feeds", "https://h.example/rss/bbb2bbb2bbb2bbb2/all.xml", "https://h.example/rss/***/all.xml"),
        ("feeds", "https://h.example/rss?uid=7&pk=CCC3#token=DDD4", "https://h.example/rss?uid=&pk=#token="),
        ("feeds", "https://h.example/rss?EEE5", "https://h.example/rss"),
        ("pinned_source_urls", "https://h.example/ja/?v=abc123", "https://h.example/ja/?v=abc123"),
        ("pinned_source_urls", "https://h.example/x/id=h_0000abc00012/", "https://h.example/x/id=h_0000abc00012/"),
        ("pinned_source_urls", "https://h.example/x?token=FFF6#apikey=GGG7", "https://h.example/x?token=#apikey="),
        ("pinned_source_urls", f"https://h.example/{'a1' * 16}/x", "https://h.example/***/x"),
    ],
)
def test_no_credentials_in_saved_urls(tmp_path: Path, table: str, url: str, saved: str) -> None:
    with closing(sqlite3.connect(tmp_path / "amane.db")) as conn:
        conn.execute(f"CREATE TABLE {table} (url TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (?)", (url,))
        conn.commit()

    assert backup_manual.collect(tmp_path / "amane.db")[table] == [{"url": saved}]


def test_columns_that_only_look_like_secrets_are_listed() -> None:
    """新列的名字像密钥时要么真是密钥 (清空), 要么写进 ``PLAIN_KEYS``."""
    looks = {
        column.name
        for table in (*backup_manual.WHOLE, *backup_manual.PARTIAL)
        for column in SQLModel.metadata.tables[table].columns
        if backup_manual._SECRET.search(column.name)
    }
    assert looks <= backup_manual.PLAIN_KEYS


# ---- 每日备份 ----


def _touch(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()


def test_daily_backup_waits_for_tasks_three_days_at_most(tmp_path: Path) -> None:
    outcomes = []
    for day in range(4):
        _touch(tmp_path / "amane.db")
        outcomes.append(daily_backup(tmp_path, busy=day > 0, now=datetime.now(UTC) + timedelta(days=day, minutes=1)))

    assert outcomes == ["made", "busy", "busy", "made"]


def test_daily_backup_is_not_repeated_when_its_note_cannot_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_path: Path, _data: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup_daily, "write_json", full)
    now = datetime.now(UTC)
    outcomes = []
    for half_hours in range(6):
        _touch(tmp_path / "amane.db")
        outcomes.append(daily_backup(tmp_path, busy=False, now=now + timedelta(minutes=1 + 30 * half_hours)))

    assert outcomes == ["made"] + ["not_due"] * 5


class _Tasks:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def list_tasks(self, **_filters: object) -> list[object]:
        if self.error is not None:
            raise self.error
        return []


@pytest.mark.parametrize("error", [OperationalError("select", {}, Exception("locked")), zlib.error("bad"), None])
def test_daily_loop_survives_any_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    alerts = AlertBoard()
    looks = 0

    async def look() -> None:
        nonlocal looks
        looks += 1
        await backup_janitor.run_daily_backup(config, _Tasks(error), alerts)  # type: ignore[arg-type]
        if looks == 2:
            raise RuntimeError("even this")

    slept = 0

    async def nap(_seconds: float) -> None:
        nonlocal slept
        slept += 1
        if slept > 5:
            raise asyncio.CancelledError

    monkeypatch.setattr(backup_janitor.asyncio, "sleep", nap)
    runner = br.CleanupRunner(tmp_path, lambda: br.AutoSettings(policy=ONLY, skip_reason="disabled", cleanup=True))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(backup_janitor.run_backup_cleanup_daily(runner, look))

    assert looks == 5
    assert bool(alerts.items()) is (error is not None)


def test_daily_backup_failure_alert_survives_cleanup_and_clears_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    alerts = AlertBoard()
    outcome: str | Exception = OSError("disk gone")

    def attempt(*_args: object, **_kwargs: object) -> str:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(backup_janitor, "daily_backup", attempt)

    def run() -> None:
        asyncio.run(backup_janitor.run_daily_backup(config, _Tasks(), alerts))  # type: ignore[arg-type]

    def daily() -> list[str]:
        return [a.code for a in alerts.items() if a.key == "daily_backup"]

    run()
    assert daily() == ["database_backup_daily"]

    backup_janitor.report_cleanup(
        alerts, br.LastRun(finished_at=FIRST, manual=False, deleted=0, freed_bytes=0, warnings=[])
    )
    assert daily() == ["database_backup_daily"]
    outcome = "busy"  # 顺延不算做成
    run()
    assert daily() == ["database_backup_daily"]

    outcome = "made"
    run()
    assert daily() == []


def test_no_daily_backup_when_automatic_cleanup_is_off(tmp_path: Path) -> None:
    _touch(tmp_path / "amane.db")
    hot = HotSettings.model_validate({"backup": {"enabled": False}})
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=hot)

    asyncio.run(backup_janitor.run_daily_backup(config, _Tasks(), AlertBoard()))  # type: ignore[arg-type]

    assert not (tmp_path / "backups").exists()


# ---- 总量 ----


def test_main_database_is_trimmed_only_a_day_after_the_notice(tmp_path: Path) -> None:
    data = tmp_path / "data"
    made = [_dated(data, day, metadata=10 + day) for day in range(8)]
    policy = RetentionPolicy(
        keep_last=1, keep_days=8, keep_weeks=0, max_total_gb=4.5 * made[0].stat().st_size / 1024**3
    )

    notice = _clean_on(data, 8, policy)
    again = apply_retention(data, policy, now=FIRST + timedelta(days=8, hours=1, minutes=1), tz=UTC)

    assert notice.deleted == again.deleted == []
    (warning,) = [w for w in again.warnings if w.code is br.WarningCode.MAIN_OVER]
    assert warning.at == FIRST + timedelta(days=9, hours=1)
    # (Q618) 「至少需要」= 清到底也留着的: 最新一份和另外最近 2 份每日备份
    kept = sum(made[day].stat().st_size for day in (5, 6, 7))
    assert warning.after == kept
    assert _clean_on(data, 9, policy).deleted == list(reversed(made[:4]))
    tight = replace(policy, max_total_gb=1e-9)
    (over,) = [
        w
        for w in apply_retention(data, tight, now=FIRST + timedelta(days=11), tz=UTC).warnings
        if w.code is br.WarningCode.OVER_LIMIT
    ]
    assert over.after == kept


# ---- 回收文件夹 ----


def _trash(data: Path) -> list[backup_trash.Trashed]:
    return backup_trash.listing(data / "backups")


def test_cleared_backups_wait_a_week_and_can_be_put_back(tmp_path: Path) -> None:
    data = tmp_path / "data"
    br.ensure_records(data)
    old = _dated(data, 0, metadata=10)
    br.write_manifest(old, br.check_backup(old))
    for day in range(1, 4):
        _dated(data, day, metadata=10)

    assert _clean_on(data, 4).deleted == [old]

    (item,) = _trash(data)
    assert not old.exists() and item.file == old.relative_to(data).as_posix()
    assert item.path.is_file() and br.manifest_path(item.path).is_file()
    assert item.purge_at == FIRST + timedelta(days=11, hours=1)
    assert plan_retention(data, ONLY, now=FIRST + timedelta(days=5), tz=UTC).entries[-1].item.path != old
    assert _clean_on(data, 10).purged == []
    item.path.rename(old)
    with closing(sqlite3.connect(old)) as conn:
        assert conn.execute("SELECT count(*) FROM metadata").fetchone() == (10,)
    kept = plan_retention(data, replace(ONLY, keep_last=9), now=FIRST + timedelta(days=10), tz=UTC)
    assert old in [e.item.path for e in kept.entries]

    assert _clean_on(data, 10).deleted == [old]  # 放回来又过期的, 重新放 7 天
    assert len(_clean_on(data, 16).purged) == 1  # 第一次剩下的旁文件
    assert _clean_on(data, 17).purged == [old.relative_to(data).as_posix()]
    assert _trash(data) == []


def _purge_ready(library: Library, films: range = range(100)) -> Path:
    """第一份已在回收文件夹里, 其余三份留着."""
    library.build(library.data / "amane.db", range(100))
    br.ensure_records(library.data)
    for day in range(4):
        when = FIRST + timedelta(days=day)
        path = library.data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        library.build(path, films if day == 0 else range(100))
        os.utime(path, (when.timestamp(), when.timestamp()))
        library.made.append(path)
    folder = backup_trash.new_folder(library.data / "backups", FIRST + timedelta(days=4))
    backup_trash.move_in(library.data, folder, library.made[0].relative_to(library.data).as_posix())
    return folder


@pytest.mark.parametrize(
    ("films", "recorded", "purged"),
    [
        pytest.param(range(100), (), True, id="all-elsewhere"),
        pytest.param(range(101), (), False, id="one-only-here"),
        pytest.param(range(101), ("N-100",), True, id="deleted-on-record"),
    ],
)
def test_entries_are_checked_again_before_really_deleting(
    library: Library, films: range, recorded: tuple[str, ...], purged: bool
) -> None:
    folder = _purge_ready(library, films)
    _record_at(library, 1, "metadata", *recorded)

    result = _clean_on(library.data, 19)

    assert bool(result.purged) is purged and folder.exists() is not purged
    assert (br.WarningCode.TRASH_UNIQUE in {w.code for w in result.warnings}) is not purged


def test_unreadable_backup_in_the_trash_is_not_erased(library: Library) -> None:
    folder = _purge_ready(library)
    (item,) = _trash(library.data)
    item.path.write_bytes(b"broken" * 100)

    result = _clean_on(library.data, 19)

    assert result.purged == [] and folder.exists()


def test_trash_over_its_cap_erases_the_oldest_first(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    _purge_ready(library)
    second = backup_trash.new_folder(library.data / "backups", FIRST + timedelta(days=5))
    spare = library.data / "backups" / "amane.db.pre-y-20260601T120000Z.bak"
    library.build(spare, range(100))
    backup_trash.move_in(library.data, second, spare.relative_to(library.data).as_posix())
    monkeypatch.setattr(backup_trash, "MAX_BYTES", sum(i.size for i in _trash(library.data)) - 1)

    result = _clean_on(library.data, 6)

    assert result.purged == [library.made[0].relative_to(library.data).as_posix()]
    assert [i.folder for i in _trash(library.data)] == [second]


def test_backups_moved_together_are_erased_oldest_first(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    for day in range(16):
        when = FIRST + timedelta(days=day)
        path = library.data / "backups" / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
        library.build(path, range(100))
        os.utime(path, (when.timestamp(), when.timestamp()))
        library.made.append(path)
    library.build(library.data / "amane.db", range(100))
    assert len(_clean_on(library.data, 16).deleted) == 13
    sizes = [item.size for item in _trash(library.data)]
    monkeypatch.setattr(backup_trash, "MAX_BYTES", sum(sizes) - 2 * min(sizes) + 1)

    result = _clean_on(library.data, 17)

    assert result.purged == [p.relative_to(library.data).as_posix() for p in library.made[:2]]


def test_low_disk_space_only_warns(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _purge_ready(library)
    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: 1024**3)

    result = _clean_on(library.data, 6)

    assert result.purged == [] and folder.exists()
    assert br.WarningCode.LOW_DISK in {w.code for w in result.warnings}


def test_trash_is_not_counted_and_not_scanned(library: Library) -> None:
    _purge_ready(library)
    kept = library.made[1:]
    cap = RetentionPolicy(max_total_gb=(sum(p.stat().st_size for p in kept) + 1) / 1024**3)

    plan = plan_retention(library.data, cap, now=FIRST + timedelta(days=5), tz=UTC)

    assert sorted(e.item.path for e in plan.entries) == kept
    assert not plan.over_limit and not plan.main_over
    assert (library.data / "backups" / backup_trash.TRASH_DIRNAME).is_dir()


def test_nothing_leaves_the_trash_while_records_are_damaged(library: Library) -> None:
    folder = _purge_ready(library)
    (library.data / "backups" / br.PINS_FILE).unlink()

    assert _clean_on(library.data, 12).purged == [] and folder.exists()
    assert _clean_on(library.data, 13).purged != []
