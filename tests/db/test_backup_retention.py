"""(fork) 数据库备份分层保留: 分层选择、总量上限、删除前的检查、只删认得的文件、清理记录."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import IO

import pytest

from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.app.backup_janitor import auto_settings
from amane.config import HotSettings
from amane.config.manager import ColdSettings, ConfigManager
from amane.db import backup_new
from amane.db import backup_retention as br
from amane.db.backup_retention import (
    BackupItem,
    DropReason,
    KeepReason,
    RetentionPolicy,
    apply_retention,
    plan_retention,
    read_cleanup_log,
    select_keep,
)
from amane.db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database, upgrade_sqlite_database
from amane.library import outputs
from amane.lineage.store import LineageStore
from amane.llm.cache import TranslationCache
from amane.llm.rulings import RulingStore
from amane.performer_flag.store import ListStore
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore
from tests.helpers import make_junction, requires_symlink

NOW = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
NO_CAP = RetentionPolicy(max_total_gb=0, min_good=0)


class _SummerTime(tzinfo):
    """3 月 8 日到 11 月 1 日 UTC-3, 其余 UTC-4: 只为覆盖夏令时切换, 不依赖系统时区库."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=-4) + self.dst(dt)

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is not None and dt.year == 2026 and (3, 8) <= (dt.month, dt.day) < (11, 1):
            return timedelta(hours=1)
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "test"

    def fromutc(self, dt: datetime) -> datetime:
        standard = dt + timedelta(hours=-4)
        return standard + self.dst(standard)


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _items(*times: str, db: str = "amane.db", size: int = 1, digest: str | None = None) -> list[BackupItem]:
    return [BackupItem(db=db, path=Path(f"{db}.{t}.bak"), when=_at(t), size=size, digest=digest) for t in times]


def _kept(items: list[BackupItem], policy: RetentionPolicy = NO_CAP, tz: tzinfo = UTC) -> dict[str, list[str]]:
    selection = select_keep(items, policy, tz)
    return {p.name.split(".", 2)[2][:-4]: [r.value for r in reasons] for p, reasons in selection.keep.items()}


@pytest.mark.parametrize(
    ("times", "policy", "expected"),
    [
        pytest.param(
            [f"2026-06-15T{h:02d}:00" for h in range(8)],
            NO_CAP,
            {"2026-06-15T07:00", "2026-06-15T06:00", "2026-06-15T05:00"},
            id="same-day-many",
        ),
        pytest.param(
            # 停了几个月: 空着的日子和星期不占名额
            ["2026-01-05T10:00", "2026-01-06T10:00", "2026-03-02T10:00", "2026-06-01T10:00", "2026-06-02T10:00"],
            RetentionPolicy(keep_last=1, keep_days=4, keep_weeks=0, max_total_gb=0),
            {"2026-06-02T10:00", "2026-06-01T10:00", "2026-03-02T10:00", "2026-01-06T10:00"},
            id="gaps-do-not-consume-slots",
        ),
        pytest.param(
            # 跨月的同一个星期 (周一 6-29 起算) 只算一周
            ["2026-06-21T10:00", "2026-06-28T10:00", "2026-06-30T10:00", "2026-07-01T10:00"],
            RetentionPolicy(keep_last=1, keep_days=0, keep_weeks=2, max_total_gb=0),
            {"2026-07-01T10:00", "2026-06-28T10:00"},
            id="week-spans-months",
        ),
    ],
)
def test_tiers(times: list[str], policy: RetentionPolicy, expected: set[str]) -> None:
    assert set(_kept(_items(*times, digest=None), policy)) == expected


@pytest.mark.parametrize(
    ("second", "digests", "merged"),
    [
        pytest.param("2026-06-15T10:09", ("a", "a"), True, id="same-content-within-10-minutes"),
        pytest.param("2026-06-15T10:09", ("a", "b"), False, id="different-content"),
        pytest.param("2026-06-15T10:09", (None, None), False, id="not-fingerprinted-yet"),
        pytest.param("2026-06-15T10:10", ("a", "a"), False, id="exactly-10-minutes-apart"),
    ],
)
def test_duplicates_need_time_and_content(second: str, digests: tuple[str | None, str | None], merged: bool) -> None:
    items = _items("2026-06-15T10:00", digest=digests[0]) + _items(second, digest=digests[1])
    selection = select_keep(items, RetentionPolicy(keep_last=2, max_total_gb=0), UTC)
    assert len(selection.keep) == (1 if merged else 2)
    assert list(selection.drop.values()) == ([DropReason.DUPLICATE] if merged else [])
    assert items[1].path in selection.keep


def test_reasons_overlap_and_dbs_are_independent() -> None:
    items = _items("2026-06-15T10:00", "2026-06-16T10:00") + _items("2026-01-01T10:00", db="sources.db")
    selection = select_keep(items, NO_CAP, UTC)
    assert selection.keep[Path("amane.db.2026-06-16T10:00.bak")] == [
        KeepReason.LATEST,
        KeepReason.DAILY,
        KeepReason.WEEKLY,
    ]
    assert Path("sources.db.2026-01-01T10:00.bak") in selection.keep
    assert not selection.drop


def test_days_follow_local_time_across_dst() -> None:
    # 夏令时开始前 UTC-4, 之后 UTC-3: 03:30Z 在前一段还是前一天, 在后一段已是当天
    tz = _SummerTime()
    policy = RetentionPolicy(keep_last=1, keep_days=10, keep_weeks=0, max_total_gb=0, min_good=0)
    before = _items("2026-03-05T12:00", "2026-03-06T03:30")
    after = _items("2026-03-09T12:00", "2026-03-10T03:30")
    selection = select_keep(before + after, policy, tz)
    # 03-06T03:30Z = 本地 03-05 23:30 (与 03-05 中午同一天); 03-10T03:30Z = 本地 03-10 00:30 (另一天)
    assert Path("amane.db.2026-03-05T12:00.bak") in selection.drop
    assert Path("amane.db.2026-03-09T12:00.bak") in selection.keep


def test_size_cap_drops_oldest_but_never_keep_last() -> None:
    gib = 1024**3
    items = _items(*[f"2026-06-{d:02d}T10:00" for d in range(1, 7)], size=gib)
    items += _items("2026-02-01T10:00", "2026-02-02T10:00", db="sources.db", size=gib)
    policy = RetentionPolicy(keep_last=2, keep_days=6, keep_weeks=0, max_total_gb=6)
    selection = select_keep(items, policy, UTC)
    assert not selection.over_limit
    # 超 2 份: 从全部库里最旧的减, sources.db 的两份属于它自己的最近两份, 不动
    assert {p for p, r in selection.drop.items() if r is DropReason.OVER_LIMIT} == {
        Path("amane.db.2026-06-01T10:00.bak"),
        Path("amane.db.2026-06-02T10:00.bak"),
    }

    tight = select_keep(items, RetentionPolicy(keep_last=2, keep_days=6, keep_weeks=0, max_total_gb=1), UTC)
    assert tight.over_limit
    assert len(tight.keep) == 4


# ==================== 落盘部分 ====================


def _db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    return path


def _age(path: Path, when: datetime = datetime(2026, 1, 1, tzinfo=UTC)) -> None:
    os.utime(path, (when.timestamp(), when.timestamp()))


def _bak(folder: Path, day: int, *, db: str = "amane.db", why: str = "pre-x", bad: bool = False) -> Path:
    path = folder / f"{db}.{why}-202606{day:02d}T100000Z.bak"
    if bad:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"broken" * 100)
    else:
        _db(path)
    _age(path)
    return path


@pytest.fixture(autouse=True)
def _no_birth_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试里的文件都是刚建的, 而用例用固定的「现在」: 创建时间只在专门的用例里给."""
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: None)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    _db(root / "amane.db")
    return root


ONE = RetentionPolicy(keep_last=1, keep_days=0, keep_weeks=0, max_total_gb=0, min_good=0)


def test_apply_deletes_expired_with_sidecars_and_logs(data: Path) -> None:
    old = _bak(data / BACKUP_DIRNAME / "a" / "b", 1, why="before-fix")
    wal, shm = old.with_name(old.name + "-wal"), old.with_name(old.name + "-shm")
    wal.write_bytes(b"")
    shm.write_bytes(b"s" * 10)
    new = _bak(data, 2)
    expected_size = old.stat().st_size + 10

    plan = plan_retention(data, ONE, now=NOW, tz=UTC)
    assert [(e.item.path, e.keep) for e in plan.entries] == [(new, True), (old, False)]
    assert old.exists()  # 只算不删

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.deleted == [old]
    assert result.freed_bytes == expected_size
    assert not old.exists() and not wal.exists() and not shm.exists()
    assert new.exists()
    (record,) = read_cleanup_log(data)
    assert record.file == old.relative_to(data).as_posix()
    assert record.reason is DropReason.EXPIRED
    assert record.size_bytes == expected_size
    assert record.kept == [br.KeptBackup(new.relative_to(data).as_posix(), "ok")]
    plan_after = plan_retention(data, ONE, now=NOW, tz=UTC)
    assert [e.checked for e in plan_after.entries] == [br.CheckState.OK]


def test_unrecognized_files_are_never_touched(data: Path, tmp_path: Path) -> None:
    backups = data / BACKUP_DIRNAME
    _bak(data, 2)
    strangers = [
        _db(data / "gone.db.pre-x-20260101T100000Z.bak"),  # 库名不是现有的库
        _db(data / "amane.db.bak"),
        _db(data / "amane.db.pre-x-20260101T100000Z.bak.part"),
        _db(backups / "notes.sqlite"),
        _db(data / "elsewhere" / "amane.db.pre-x-20260101T100000Z.bak"),  # 不在扫描范围
        backups / "purge.jsonl",
    ]
    strangers[-1].write_text("{}", encoding="utf-8")
    orphan_wal = backups / "gone.db.pre-y-20260101T100000Z.bak-wal"
    orphan_wal.write_bytes(b"w")
    strangers.append(orphan_wal)
    for path in strangers:
        _age(path)

    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert all(p.exists() for p in strangers)


@pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
def test_links_are_not_followed(data: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    older = _bak(outside, 1)
    (data / BACKUP_DIRNAME).mkdir()
    make_junction(data / BACKUP_DIRNAME / "jn", outside)
    _bak(data, 2)

    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert older.exists()


@requires_symlink
def test_symlinked_file_is_not_a_backup(data: Path, tmp_path: Path) -> None:
    target = _bak(tmp_path / "outside", 1)
    link = data / target.name
    link.symlink_to(target)
    _bak(data, 2)

    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert link.exists() and target.exists()


def test_bad_backup_takes_no_slot_and_is_not_deleted(data: Path) -> None:
    good_old = _bak(data, 1)
    good = _bak(data, 2)
    bad = _bak(data, 3, bad=True)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.deleted == [good_old]
    assert bad.exists() and good.exists()
    assert [(w.code, w.target) for w in result.warnings] == [(br.WarningCode.FAILED_CHECK, bad.name)]


def test_nothing_is_deleted_without_a_verified_backup(data: Path) -> None:
    broken = [_bak(data, day, bad=True) for day in (1, 2, 3)]
    empty = data / "amane.db.pre-x-20260604T100000Z.bak"
    empty.write_bytes(b"")
    _age(empty)
    _db(data / "sources.db")
    other_old, other_new = _bak(data, 1, db="sources.db"), _bak(data, 2, db="sources.db")

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.deleted == [other_old]  # 只有那个库一份都不删
    assert all(p.exists() for p in [*broken, empty, other_new])
    assert (br.WarningCode.NO_VERIFIED, "amane.db") in [(w.code, w.target) for w in result.warnings]


@pytest.mark.parametrize("by", ["name", "mtime"])
def test_recent_backups_are_never_deleted(data: Path, by: str) -> None:
    newest = data / "amane.db.pre-b-20260630T115900Z.bak"
    _db(newest)
    _age(newest)  # 只有名字是新的; 不调的话它的修改时间在 NOW 之后, 会按「时间在未来」另算
    if by == "name":
        young = data / "amane.db.pre-a-20260630T115500Z.bak"
        _db(young)
        _age(young)
    else:
        young = _bak(data, 1)
        _age(young, NOW - timedelta(minutes=5))

    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert young.exists()


def test_check_result_is_cached_by_size_and_mtime(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _bak(data, 2)
    calls: list[Path] = []
    real = br.check_backup

    def counting(path: Path, **kwargs: bool) -> br.CheckResult:
        calls.append(path)
        return real(path, **kwargs)

    monkeypatch.setattr(br, "check_backup", counting)
    apply_retention(data, ONE, now=NOW, tz=UTC)
    apply_retention(data, ONE, now=NOW, tz=UTC)
    assert calls == [kept]
    saved = json.loads((data / BACKUP_DIRNAME / "verified.json").read_text(encoding="utf-8"))
    assert list(saved) == [kept.name]
    _age(kept, datetime(2026, 2, 1, tzinfo=UTC))
    apply_retention(data, ONE, now=NOW, tz=UTC)
    assert calls == [kept, kept]


def test_no_backups_writes_nothing(data: Path) -> None:
    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert not (data / BACKUP_DIRNAME).exists()


def test_unwritable_state_dir_skips(data: Path) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    (data / BACKUP_DIRNAME).write_bytes(b"not a directory")

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.skipped == "not_writable"
    assert old.exists()


def test_concurrent_runs_delete_once(data: Path) -> None:
    olds = [_bak(data, day) for day in range(1, 6)]
    _bak(data, 6)
    results: list[br.RetentionResult] = []
    threads = [
        threading.Thread(target=lambda: results.append(apply_retention(data, ONE, now=NOW, tz=UTC))) for _ in "ab"
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(p for r in results for p in r.deleted) == olds
    assert len(read_cleanup_log(data, limit=100)) == 5


# ==================== 后台清理与 backup_sqlite_database ====================


@pytest.fixture
def runner(data: Path):
    state = br.AutoSettings(policy=ONE)
    runner = br.CleanupRunner(data, lambda: state)
    br.set_cleanup_runner(runner)
    yield runner
    br.set_cleanup_runner(None)


@pytest.mark.parametrize("subdir", [None, "facet-names", "genre-canon"])
def test_new_backup_triggers_cleanup(data: Path, runner: br.CleanupRunner, subdir: str | None) -> None:
    old = _bak(data / BACKUP_DIRNAME, 1)
    dest = None if subdir is None else data / BACKUP_DIRNAME / subdir

    made = backup_sqlite_database(data / "amane.db", dest_dir=dest, label="t")
    assert runner.wait(30)

    assert made is not None and made.is_file()
    assert not old.exists()
    assert not list(data.rglob("*.part"))
    saved = json.loads((data / BACKUP_DIRNAME / "verified.json").read_text(encoding="utf-8"))
    assert made.relative_to(data).as_posix() in saved


@pytest.mark.parametrize("skip", ["disabled", "test_mode"])
def test_runner_skips_with_reason(data: Path, skip: str) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    runner = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE, skip_reason=skip))
    runner.request()
    assert runner.wait(30)
    assert old.exists()


def test_without_runner_nothing_is_deleted(data: Path) -> None:
    olds = [_bak(data, day) for day in range(1, 8)]
    assert backup_sqlite_database(data / "amane.db", label="t") is not None
    assert all(p.exists() for p in olds)


def test_new_backup_failing_check_is_removed(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "check_backup", lambda _path, **_kw: br.CheckResult(br.CheckState.BAD))
    with pytest.raises(RuntimeError, match="完整性检查"):
        backup_sqlite_database(data / "amane.db", label="t")
    assert [p.name for p in data.iterdir()] == ["amane.db"]


@pytest.mark.parametrize(
    ("field", "low", "high", "left"),
    [
        pytest.param("enabled", False, True, (5, 1), id="enabled"),
        pytest.param("keep_last", 1, 3, (1, 3), id="keep_last"),
        pytest.param("keep_days", 0, 3, (1, 3), id="keep_days"),
        pytest.param("keep_weeks", 0, 3, (1, 3), id="keep_weeks"),
        pytest.param("max_total_gb", 1e-9, 0, (1, 3), id="max_total_gb"),
    ],
)
def test_settings_change_what_is_deleted(
    tmp_path: Path, field: str, low: float, high: float, left: tuple[int, int]
) -> None:
    for value, expected in zip((low, high), left, strict=True):
        root = tmp_path / str(value)
        _db(root / "amane.db")
        for day in (1, 8, 15, 16, 17):
            _bak(root, day)
        backup: dict[str, object] = {"keep_last": 1, "keep_days": 0, "keep_weeks": 0, "max_total_gb": 0}
        if field == "max_total_gb":
            backup["keep_days"] = 3
        backup[field] = value
        hot = HotSettings.model_validate({"backup": backup, "test_mode": {"enabled": False}})
        config = ConfigManager(cold=ColdSettings(data_dir=root), hot=hot)
        runner = br.CleanupRunner(root, partial(auto_settings, config))
        runner.request()
        assert runner.wait(30)
        assert len(list(root.glob("*.bak"))) == expected, value


@pytest.mark.parametrize(
    ("hot", "reason"),
    [
        pytest.param({"test_mode": {"enabled": False}}, None, id="on"),
        pytest.param({"test_mode": {"enabled": True}}, None, id="test-mode-does-not-matter"),
        pytest.param({"backup": {"enabled": False}}, "disabled", id="disabled"),
    ],
)
def test_auto_settings_skip_reason(tmp_path: Path, hot: dict[str, object], reason: str | None) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings.model_validate(hot))
    assert auto_settings(config).skip_reason == reason


# ==================== 行数突然变少 ====================


def _tables(path: Path, **tables: int) -> Path:
    """按 表名=行数 建库 (覆盖)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        for name, rows in tables.items():
            conn.execute(f"CREATE TABLE {name} (x)")
            conn.executemany(f"INSERT INTO {name} VALUES (?)", [(i,) for i in range(rows)])
        conn.commit()
    return path


FIRST_DAY = datetime(2026, 6, 1, 10, tzinfo=UTC)


def _series(data: Path, rows: list[dict[str, int]]) -> list[Path]:
    """amane.db 的备份, 从 6 月 1 日起每天一份."""
    made: list[Path] = []
    for index, tables in enumerate(rows):
        when = FIRST_DAY + timedelta(days=index)
        path = _tables(data / BACKUP_DIRNAME / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak", **tables)
        _age(path, when)
        made.append(path)
    return made


def _codes(result: br.RetentionResult | br.RetentionPlan) -> set[br.WarningCode]:
    return {w.code for w in result.warnings}


TWO = RetentionPolicy(keep_last=2, keep_days=0, keep_weeks=0, max_total_gb=0, min_good=0)


def test_a_fast_growing_database_is_cleaned_normally(data: Path) -> None:
    """两周里从 1,000 行长到 9,000 行: 旧备份比今天少是正常的, 全部算好备份, 只按分层留."""
    sizes = [1000 + 8000 * i // 13 for i in range(14)]
    _tables(data / "amane.db", metadata=9000)
    made = _series(data, [{"metadata": n} for n in sizes])

    result = apply_retention(data, TWO, now=FIRST_DAY + timedelta(days=14), tz=UTC)
    assert sorted(result.deleted) == made[:12]
    assert result.warnings == []


@pytest.mark.parametrize(
    ("db", "earlier", "later", "tables"),
    [
        pytest.param("amane.db", {"metadata": 9, "tasks": 500}, {"metadata": 9, "tasks": 0}, [], id="queue-emptied"),
        pytest.param("amane.db", {"actors": 10}, {"actors": 5}, [], id="exactly-half"),
        pytest.param("amane.db", {"actors": 10}, {"actors": 4}, ["actors"], id="under-half"),
        pytest.param("amane.db", {"media_files": 10}, {"other": 1}, ["media_files"], id="table-gone"),
        pytest.param("amane.db", {"metadata": 0}, {"metadata": 0, "actors": 3}, [], id="nothing-before"),
        pytest.param("custom.db", {"big": 100, "small": 99}, {"big": 49, "small": 0}, ["big"], id="unmapped"),
    ],
)
def test_which_tables_count_as_dropped(
    db: str, earlier: dict[str, int], later: dict[str, int], tables: list[str]
) -> None:
    assert list(br.shrunk_tables(db, earlier, later)) == tables


@pytest.mark.parametrize(
    ("live", "code"),
    [
        pytest.param({"metadata": 40}, br.WarningCode.LIVE_DROPPED, id="under-half"),
        pytest.param({"metadata": 0}, br.WarningCode.LIVE_DROPPED, id="emptied"),
        pytest.param({"other": 1}, br.WarningCode.LIVE_DROPPED, id="table-gone"),
        pytest.param(None, br.WarningCode.LIVE_UNREADABLE, id="unreadable"),
    ],
)
def test_nothing_is_deleted_when_database_in_use_lost_rows(
    data: Path, live: dict[str, int] | None, code: br.WarningCode
) -> None:
    made = _series(data, [{"metadata": 100}] * 4)
    if live is None:
        (data / "amane.db").write_bytes(b"broken" * 100)
    else:
        _tables(data / "amane.db", **live)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.deleted == []
    assert all(p.exists() for p in made)
    assert code in _codes(result)
    # 页面上的试算也提醒, 且一份都不标成要删
    plan = plan_retention(data, ONE, now=NOW, tz=UTC)
    assert code in _codes(plan)
    assert all(e.keep for e in plan.entries)


def test_backups_without_tables_are_not_good_backups(data: Path) -> None:
    made = _series(data, [{}, {}])
    for path in made:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA user_version = 1")
            conn.commit()
        _age(path)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)
    assert result.deleted == []
    assert {br.WarningCode.NO_VERIFIED, br.WarningCode.FAILED_CHECK} <= _codes(result)


def test_main_tables_exist_in_real_schemas(tmp_path: Path) -> None:
    """对照里的表改名时这里报错."""
    upgrade_sqlite_database(tmp_path / "amane.db", backup=False)

    async def build() -> None:
        pages = RawPageStore(tmp_path / "raw-pages.db")
        sources = SourcesStore(tmp_path / "sources.db", pages)
        lineage = LineageStore(tmp_path / "lineage.db")
        translations = TranslationCache(tmp_path / "translations.db")
        rulings = RulingStore(tmp_path / "llm_rulings.db")
        lists = ListStore(tmp_path / "performer-lists.db")
        await sources.connection()
        await lineage.connection()
        await pages._ensure()
        await translations._ensure()
        await rulings._ensure()
        await lists._db()
        for store in (sources, lineage, pages, translations, rulings, lists):
            await store.close()

    asyncio.run(build())
    with closing(sqlite3.connect(tmp_path / "outputs.db")) as conn:
        conn.executescript(outputs._SCHEMA)

    for db, tables in br.MAIN_TABLES.items():
        with closing(sqlite3.connect(tmp_path / db)) as conn:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert set(tables) <= present, db


# ==================== 新备份检查不了、先记后删、启动延迟 ====================


@pytest.mark.parametrize("failures", [1, 3])
def test_new_backup_that_cannot_be_checked_does_not_block(
    data: Path, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    calls: list[Path] = []
    waits: list[float] = []
    real = br.check_backup

    def busy(path: Path, **kwargs: bool) -> br.CheckResult:
        calls.append(path)
        return br.CheckResult(br.CheckState.UNKNOWN) if len(calls) <= failures else real(path, **kwargs)

    monkeypatch.setattr(br, "check_backup", busy)
    monkeypatch.setattr(backup_new.time, "sleep", waits.append)

    made = backup_sqlite_database(data / "amane.db", label="t")
    assert made is not None and made.is_file()
    assert len(calls) == min(failures + 1, 3)
    assert waits == [1] * (len(calls) - 1)


def test_new_backup_error_says_what_to_do(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "check_backup", lambda _path, **_kw: br.CheckResult(br.CheckState.BAD))
    with pytest.raises(RuntimeError, match=r"很可能已损坏.*amane\.db.*下一步"):
        backup_sqlite_database(data / "amane.db", label="t")


def test_record_is_written_before_deleting(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    seen: list[list[str]] = []

    def locked(self: Path, missing_ok: bool = False) -> None:
        seen.append([r.file for r in read_cleanup_log(data)])
        raise PermissionError("in use")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", locked)
        result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert seen == [[old.relative_to(data).as_posix()]]  # 删之前记录已经落盘
    assert result.deleted == []
    assert old.exists()
    (record,) = read_cleanup_log(data)
    assert record.deleted is False
    assert br.WarningCode.DELETE_FAILED in _codes(result)
    # 之后删成了: 同一个文件只列一条
    apply_retention(data, ONE, now=NOW, tz=UTC)
    assert [r.deleted for r in read_cleanup_log(data)] == [True]


def test_first_daily_run_waits_after_startup(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[object] = []

    class _Stop(Exception):
        pass

    async def sleep(seconds: float) -> None:
        events.append(seconds)
        if len(events) > 3:
            raise _Stop

    runner = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE))
    monkeypatch.setattr(runner, "request", lambda: events.append("run"))
    monkeypatch.setattr(runner, "release", lambda: events.append("release"))
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(backup_janitor.asyncio, "sleep", sleep)
    try:
        with pytest.raises(_Stop):
            loop.run_until_complete(backup_janitor.run_backup_cleanup_daily(runner))
    finally:
        loop.close()
    assert events == [600, "release", "run", 24 * 3600]


# ==================== 指纹、半成品、手动清理、整套跑一遍 ====================


@pytest.mark.parametrize("same", [True, False])
def test_only_identical_backups_within_10_minutes_are_merged(data: Path, same: bool) -> None:
    first = data / "amane.db.pre-a-20260601T100000Z.bak"
    second = data / "amane.db.pre-b-20260601T100500Z.bak"
    _db(first)
    if same:
        shutil.copy2(first, second)
    else:
        _tables(second, t=2)
    _age(first)
    _age(second)
    policy = RetentionPolicy(keep_last=2, keep_days=0, keep_weeks=0, max_total_gb=0, min_good=0)

    result = apply_retention(data, policy, now=NOW, tz=UTC)
    assert result.deleted == ([first] if same else [])
    assert second.exists()


def test_two_backups_of_an_unchanged_database_have_the_same_fingerprint(data: Path) -> None:
    first = backup_sqlite_database(data / "amane.db", label="a")
    second = backup_sqlite_database(data / "amane.db", label="b")
    assert first is not None and second is not None
    assert br.check_backup(first).sha256 == br.check_backup(second).sha256


@pytest.mark.parametrize(
    ("name", "age", "removed"),
    [
        pytest.param("amane.db.pre-migrate-x-20260601T100000123456Z.bak.part", timedelta(days=2), True, id="ours"),
        pytest.param("amane.db.pre-migrate-x-20260601T100000123456Z.bak.part", timedelta(hours=23), False, id="young"),
        pytest.param("amane.db.pre-x-20260601T100000Z.bak.part", timedelta(days=2), False, id="not-our-name"),
        pytest.param("gone.db.pre-migrate-x-20260601T100000123456Z.bak.part", timedelta(days=2), False, id="no-db"),
        pytest.param("amane.db.download.part", timedelta(days=2), False, id="other-part"),
    ],
)
def test_leftover_part_files(data: Path, name: str, age: timedelta, removed: bool) -> None:
    part = data / BACKUP_DIRNAME / name
    part.parent.mkdir()
    part.write_bytes(b"half")
    # 名字里的时刻与修改时间取较晚者
    now = backup_stamp_or(name, NOW) + age
    _age(part, now - age)
    journal = part.with_name(part.name + "-wal")
    journal.write_bytes(b"w")

    apply_retention(data, ONE, now=now, tz=UTC)
    assert part.exists() is not removed
    assert journal.exists() is not removed
    records = read_cleanup_log(data)
    assert [(r.file, r.reason) for r in records] == (
        [(part.relative_to(data).as_posix(), DropReason.STALE_PART)] if removed else []
    )


def test_manual_request_runs_in_background_even_when_disabled(data: Path) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    gate = threading.Event()

    def settings() -> br.AutoSettings:
        assert gate.wait(30)
        return br.AutoSettings(policy=ONE, skip_reason="disabled")

    runner = br.CleanupRunner(data, settings)
    runner.request(manual=True)  # 立即返回
    assert runner.running and runner.last_run is None
    gate.set()
    assert runner.wait(30)
    assert not old.exists()
    assert runner.last_run is not None and (runner.last_run.manual, runner.last_run.deleted) == (True, 1)


def test_sixty_days_of_backups(data: Path) -> None:
    """跨 60 天、每天一份、两个库: 剩下的正好是规则该留的; 总量上限再紧, 每个库最近 3 份也在."""
    _db(data / "sources.db")
    folder = data / BACKUP_DIRNAME
    made: dict[str, dict[int, Path]] = {}
    for db in ("amane.db", "sources.db"):
        for back in range(1, 61):
            when = NOW - timedelta(days=back)
            path = _db(folder / f"{db}.pre-x-{when:%Y%m%dT%H%M%SZ}.bak")
            _age(path, when)
            made.setdefault(db, {})[back] = path

    def left(db: str) -> set[int]:
        return {back for back, path in made[db].items() if path.exists()}

    apply_retention(data, RetentionPolicy(), now=NOW, tz=UTC)
    # NOW 是周二: 最近 4 个有备份的日子 + 最近 3 个有备份的星期 (6-29 周、6-22 周、6-15 周各最后一份)
    assert left("amane.db") == left("sources.db") == {1, 2, 3, 4, 9}

    apply_retention(data, RetentionPolicy(max_total_gb=1e-9), now=NOW, tz=UTC)
    assert left("amane.db") == left("sources.db") == {1, 2, 3}


def test_backup_dirname_matches_migration_module() -> None:
    assert br.BACKUP_DIRNAME == BACKUP_DIRNAME


def backup_stamp_or(name: str, fallback: datetime) -> datetime:
    return br.backup_stamp(name) or fallback


def test_stamp_parsing() -> None:
    assert br.backup_stamp("amane.db.before-x-20261210T0506Z.bak") == datetime(2026, 12, 10, 5, 6, tzinfo=UTC)
    assert br.backup_stamp("amane.db.pre-migrate-a-20261210T050648123456Z.bak") == datetime(
        2026, 12, 10, 5, 6, 48, tzinfo=UTC
    )
    assert br.backup_stamp("amane.db.pre-x-99999999T999999Z.bak") is None
    assert br.backup_stamp("amane.db.manual.bak") is None


# ==================== 坏页、时间异常、检查不了 ====================


def _corrupt_leaf_page(path: Path) -> None:
    """建一个多页的库, 再弄坏中间一个叶子页的单元指针: 打得开、数得出行数, 只有 quick_check 看得出."""
    _tables(path, big=3000)
    raw = bytearray(path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    offset = next(o for o in range(size, len(raw), size) if raw[o] == 0x0D)
    raw[offset + 8 : offset + 10] = b"\xff\xff"
    path.write_bytes(bytes(raw))


def test_damaged_middle_page_is_found(data: Path) -> None:
    good = _bak(data, 1)
    damaged = data / "amane.db.pre-x-20260602T100000Z.bak"
    _corrupt_leaf_page(damaged)
    _age(damaged)
    with closing(sqlite3.connect(damaged)) as conn:
        assert conn.execute("SELECT count(*) FROM big").fetchone() == (3000,)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == []
    assert good.exists() and damaged.exists()
    assert (br.WarningCode.FAILED_CHECK, damaged.name) in [(w.code, w.target) for w in result.warnings]


def test_content_problems_are_not_damage(tmp_path: Path) -> None:
    path = tmp_path / "x.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (NULL)")
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE t (x NOT NULL)'")
        conn.commit()

    check = br.check_backup(path)

    assert check.state is br.CheckState.OK
    assert "NULL value in t.x" in check.detail


def test_file_that_cannot_be_read_is_unknown_not_damaged(tmp_path: Path) -> None:
    assert br.check_backup(tmp_path / "gone.db").state is br.CheckState.UNKNOWN


def test_nothing_is_deleted_when_the_record_cannot_be_written(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)

    def full(_data_dir: Path, _record: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(br, "_append_log", full)
    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == []
    assert old.exists()
    assert br.WarningCode.DELETE_FAILED in _codes(result)


def test_database_in_use_is_compared_with_the_latest_backup(data: Path) -> None:
    made = _series(data, [{"metadata": n} for n in (100, 400, 400)])
    _tables(data / "amane.db", metadata=150)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == []
    assert all(p.exists() for p in made)
    assert br.WarningCode.LIVE_DROPPED in _codes(result)


def test_backup_that_cannot_be_checked_is_not_called_damaged(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, busy, new = _bak(data, 1), _bak(data, 2), _bak(data, 3)
    real = br.check_backup

    def sometimes(path: Path, **kwargs: bool) -> br.CheckResult:
        return br.CheckResult(br.CheckState.UNKNOWN) if path == busy else real(path, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(br, "check_backup", sometimes)
        result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == [old]
    assert br.WarningCode.UNCHECKABLE in _codes(result)
    assert br.WarningCode.FAILED_CHECK not in _codes(result)
    # 页面试算: 记着「检查不了」, 不说下次会删它
    entry = next(e for e in plan_retention(data, ONE, now=NOW, tz=UTC).entries if e.item.path == busy)
    assert (entry.checked, entry.keep, entry.reasons, entry.drop_reason) == (
        br.CheckState.UNKNOWN,
        True,
        [KeepReason.UNCHECKABLE],
        None,
    )
    # 下次查得了就照常处理
    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == [busy]
    assert new.exists()


def test_backups_dated_in_the_future_take_no_slot(data: Path) -> None:
    old, new = _bak(data, 1), _bak(data, 2)
    future = _db(data / "amane.db.pre-x-20270101T100000Z.bak")
    _age(future)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == [old]
    assert new.exists() and future.exists()
    assert [(w.code, w.target) for w in result.warnings] == [(br.WarningCode.FUTURE_TIME, future.name)]
    entry = next(e for e in plan_retention(data, ONE, now=NOW, tz=UTC).entries if e.item.path == future)
    assert entry.reasons == [KeepReason.FUTURE]


@pytest.mark.parametrize(
    ("seconds", "reason"),
    [
        pytest.param(915_148_800, KeepReason.TIME_UNKNOWN, id="year-1999"),
        pytest.param(95_617_584_000, KeepReason.FUTURE, id="year-5000"),
    ],
)
def test_strange_file_times_do_not_stop_the_run(data: Path, seconds: int, reason: KeepReason) -> None:
    old, new = _bak(data, 1), _bak(data, 2)
    strange = _db(data / "amane.db.manual.bak")
    try:
        os.utime(strange, (seconds, seconds))
    except OSError, OverflowError:
        pytest.skip("这个文件系统存不了这个时间")

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.deleted == [old]
    assert new.exists() and strange.exists()
    entry = next(e for e in plan_retention(data, ONE, now=NOW, tz=UTC).entries if e.item.path == strange)
    assert reason in entry.reasons


@pytest.mark.parametrize("seconds", [-11_644_473_600.0, 1e20])
def test_file_times_out_of_range_are_unknown(seconds: float) -> None:
    assert br._file_time(seconds) is None


@pytest.mark.parametrize(
    "broken",
    [
        {"rows": {"t": "many"}},
        {"rows": [1]},
        {"rows": {"t": float("inf")}},
        {"state": "?"},
        {"sha256": 1, "rows": None},
    ],
)
def test_wrong_types_in_saved_results_mean_check_again(data: Path, broken: dict[str, object]) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    apply_retention(data, RetentionPolicy(keep_last=2, max_total_gb=0), now=NOW, tz=UTC)
    saved = data / BACKUP_DIRNAME / "verified.json"
    cache = json.loads(saved.read_text(encoding="utf-8"))
    for entry in cache.values():
        entry.update(broken)
    saved.write_text(json.dumps(cache), encoding="utf-8")

    plan_retention(data, ONE, now=NOW, tz=UTC)
    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == [old]


def test_passed_backups_are_checked_again_after_a_week(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bak(data, 2)
    calls: list[Path] = []
    real = br.check_backup

    def counting(path: Path, **kwargs: bool) -> br.CheckResult:
        calls.append(path)
        return real(path, **kwargs)

    monkeypatch.setattr(br, "check_backup", counting)
    for days, expected in ((0, 1), (6, 1), (8, 2)):
        apply_retention(data, ONE, now=NOW + timedelta(days=days), tz=UTC)
        assert len(calls) == expected, days


def test_fingerprint_only_for_backups_with_a_close_neighbour(data: Path) -> None:
    alone = _bak(data, 1)
    close = [_db(data / f"amane.db.pre-{n}-20260605T100{n}00Z.bak") for n in (1, 2)]
    for path in close:
        _age(path)

    apply_retention(data, RetentionPolicy(max_total_gb=0), now=NOW, tz=UTC)

    saved = json.loads((data / BACKUP_DIRNAME / "verified.json").read_text(encoding="utf-8"))
    assert saved[alone.name]["sha256"] is None
    assert all(saved[p.name]["sha256"] for p in close if p.exists())


def test_recently_created_file_is_not_deleted(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """刚拷进来的旧备份: 名字和修改时间都旧, 创建时间是新的."""
    old, _new = _bak(data, 1), _bak(data, 2)
    created = (NOW - timedelta(minutes=5)).timestamp()
    monkeypatch.setattr(br, "_birth_seconds", lambda _st: created)

    assert apply_retention(data, ONE, now=NOW, tz=UTC).deleted == []
    assert old.exists()


def test_backup_belongs_to_the_longest_database_name(data: Path) -> None:
    _db(data / "amane.db.old.db")
    other = _db(data / "amane.db.old.db.pre-x-20260601T100000Z.bak")
    _age(other)

    (entry,) = plan_retention(data, ONE, now=NOW, tz=UTC).entries

    assert entry.item.db == "amane.db.old.db"


# ==================== 半成品、旁文件、链接 ====================


def test_complete_part_gets_its_name_back(data: Path) -> None:
    part = _db(data / "amane.db.pre-migrate-x-20260601T100000123456Z.bak.part")
    _age(part)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    final = part.with_name(part.name.removesuffix(".part"))
    assert result.deleted == []
    assert final.is_file() and not part.exists()
    assert [e.item.path for e in plan_retention(data, ONE, now=NOW, tz=UTC).entries] == [final]


def test_part_with_an_open_transaction_is_removed(data: Path) -> None:
    part = _db(data / "amane.db.pre-migrate-x-20260601T100000123456Z.bak.part")
    _age(part)
    journal = part.with_name(part.name + "-journal")
    journal.write_bytes(b"j")

    apply_retention(data, ONE, now=NOW, tz=UTC)

    assert not part.exists() and not journal.exists()


def test_orphan_sidecars_of_backups_are_removed(data: Path) -> None:
    kept_main = _bak(data, 2)
    orphan = [data / f"amane.db.pre-x-20260101T100000Z.bak{s}" for s in ("-wal", "-shm")]
    young = data / "amane.db.pre-y-20260101T100000Z.bak-wal"
    others = [
        data / "amane.db-wal",
        data / "amane.db-shm",
        kept_main.with_name(kept_main.name + "-shm"),
        data / "gone.db.pre-x-20260101T100000Z.bak-wal",
    ]
    for path in [*orphan, young, *others]:
        path.write_bytes(b"w")
        _age(path)
    _age(young, NOW - timedelta(hours=1))

    apply_retention(data, ONE, now=NOW, tz=UTC)

    assert not any(p.exists() for p in orphan)
    assert young.exists() and all(p.exists() for p in others)
    records = read_cleanup_log(data)
    assert sorted((r.file, r.reason) for r in records) == sorted((p.name, DropReason.ORPHAN_SIDECAR) for p in orphan)


def test_record_without_delete_is_not_shown_as_deleted(data: Path) -> None:
    """写完记录还没删就被强行结束: 文件还在就不算删了, 下一轮补删后才算."""
    old, _new = _bak(data, 1), _bak(data, 2)
    (data / BACKUP_DIRNAME).mkdir()
    record = {"time": NOW.isoformat(), "file": old.name, "size_bytes": 1, "reason": "expired", "kept": []}
    (data / BACKUP_DIRNAME / "cleanup-log.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert [r.deleted for r in read_cleanup_log(data)] == [False]

    apply_retention(data, ONE, now=NOW, tz=UTC)

    assert [(r.file, r.deleted) for r in read_cleanup_log(data)] == [(old.name, True)]


@pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
def test_backups_folder_that_is_a_link_is_left_alone(data: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    target = _bak(elsewhere, 1)
    make_junction(data / BACKUP_DIRNAME, elsewhere)
    old, _new = _bak(data, 2), _bak(data, 3)

    result = apply_retention(data, ONE, now=NOW, tz=UTC)

    assert result.skipped == "backups_is_link"
    assert old.exists() and target.exists()
    assert [p.name for p in elsewhere.iterdir()] == [target.name]
    assert br.WarningCode.BACKUPS_IS_LINK in _codes(plan_retention(data, ONE, now=NOW, tz=UTC))


# ==================== 启动、被占用、结果与告警 ====================


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 上打开着的文件不能改名 / 删除")
@pytest.mark.parametrize("bad", [False, True], ids=["good", "bad"])
def test_occupied_new_backup(data: Path, monkeypatch: pytest.MonkeyPatch, bad: bool) -> None:
    held: list[IO[bytes]] = []
    real = br.check_backup

    def occupy(path: Path, **kwargs: bool) -> br.CheckResult:
        check = real(path, **kwargs)
        if path.name.endswith(".part"):
            held.append(path.open("rb"))  # 别的程序打开着它
            if bad:
                return br.CheckResult(br.CheckState.BAD)
        return check

    monkeypatch.setattr(br, "check_backup", occupy)
    try:
        if bad:
            # 删不掉也要报出那段说明; 原库是好的就说原库是好的
            with pytest.raises(RuntimeError, match=r"原库.*检查是好的"):
                backup_sqlite_database(data / "amane.db", label="t")
            return
        made = backup_sqlite_database(data / "amane.db", label="t")
    finally:
        for handle in held:
            handle.close()
    assert made is not None and made.is_file() and made.name.endswith(".bak.part")
    # 满一天后清理把名字改回来
    monkeypatch.setattr(br, "check_backup", real)
    apply_retention(data, ONE, now=datetime.now(UTC) + timedelta(days=2))
    assert made.with_name(made.name.removesuffix(".part")).is_file()


def test_bad_source_database_says_to_move_it_away(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(br, "check_backup", lambda _path, **_kw: br.CheckResult(br.CheckState.BAD))
    with pytest.raises(RuntimeError, match=r"amane\.db-wal、amane\.db-shm 一起移走"):
        backup_sqlite_database(data / "amane.db", label="t")


def test_startup_runner_waits_for_release(data: Path) -> None:
    old, _new = _bak(data, 1), _bak(data, 2)
    runner = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE), hold_auto=True)
    runner.request()
    assert runner.wait(30)
    assert old.exists()

    runner.release()
    runner.request()
    assert runner.wait(30)
    assert not old.exists()


def test_registered_runner_holds_automatic_cleanup(tmp_path: Path) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    runner = backup_janitor.register_backup_cleanup(config)
    try:
        runner.request()
        assert not runner.running and runner.last_run is None
    finally:
        br.set_cleanup_runner(None)


@pytest.mark.parametrize("writable", [True, False])
def test_last_run_is_kept_and_reported(data: Path, monkeypatch: pytest.MonkeyPatch, writable: bool) -> None:
    (data / BACKUP_DIRNAME).mkdir()
    _bak(data, 1, bad=True)
    if not writable:
        monkeypatch.setattr(br, "_writable", lambda _folder: False)
        monkeypatch.setattr(br, "_write_json", _refuse)
    seen: list[br.LastRun] = []
    runner = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE))
    runner.listen(seen.append)
    runner.request()
    assert runner.wait(30)

    last = runner.last_run
    assert last is not None and seen == [last]
    assert last.skipped == (None if writable else "not_writable")
    assert bool(last.warnings) is writable
    reloaded = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE))
    assert reloaded.last_run == (last if writable else None)


def _refuse(_path: Path, _data: object) -> None:
    raise PermissionError("read only")


def test_failed_run_keeps_the_reason(data: Path) -> None:
    def broken() -> br.AutoSettings:
        raise ValueError("boom")

    runner = br.CleanupRunner(data, broken)
    runner.request()
    assert runner.wait(30)

    assert runner.last_run is not None
    assert (runner.last_run.skipped, runner.last_run.detail) == ("failed", "ValueError: boom")


def test_cleanup_problems_raise_an_alert_until_fixed() -> None:
    board = AlertBoard()
    warning = br.RetentionWarning(br.WarningCode.NO_VERIFIED, "amane.db")
    run = br.LastRun(NOW, False, 0, 0, [warning])

    backup_janitor.report_cleanup(board, run)
    (alert,) = board.items()
    assert alert.params == {"reason": "", "count": "1", "detail": "amane.db"}

    backup_janitor.report_cleanup(board, br.LastRun(NOW, False, 0, 0, [], skipped="not_writable"))
    assert board.items()[0].params["reason"] == "not_writable"

    backup_janitor.report_cleanup(board, br.LastRun(NOW, False, 1, 1, []))
    assert board.items() == []


def test_alert_is_registered_from_the_cleanup_thread(data: Path) -> None:
    _bak(data, 1, bad=True)
    board = AlertBoard()

    async def run() -> None:
        runner = br.CleanupRunner(data, lambda: br.AutoSettings(policy=ONE))
        backup_janitor.watch_backup_cleanup(runner, board)
        runner.request()
        assert await asyncio.to_thread(runner.wait, 30)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert [a.code for a in board.items()] == ["database_backup_cleanup"]


# ==================== 内容变少、缺表、钉住、登记 ====================

TIGHT = RetentionPolicy(keep_last=1, keep_days=0, keep_weeks=0, max_total_gb=0)
"""只留最新一份 (「判为完整的不足 3 份不清」照默认)."""

FULL = {"metadata": 100, "media_files": 100, "actors": 100, "reviews": 10}
NO_ACTORS = {"metadata": 100, "media_files": 100, "reviews": 10}


def _day(data: Path, index: int, tables: dict[str, int] | None, *, version: int = 0) -> Path:
    """第 ``index`` 天的备份; ``tables`` 为 ``None`` 时是截断的文件."""
    when = FIRST_DAY + timedelta(days=index)
    path = data / BACKUP_DIRNAME / f"amane.db.pre-x-{when:%Y%m%dT%H%M%SZ}.bak"
    _tables(path, **(FULL if tables is None else tables))
    if tables is None:
        path.write_bytes(path.read_bytes()[:3000])
    elif version:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
    _age(path, when)
    return path


def _daily(data: Path, series: list[dict[str, int] | None]) -> list[Path]:
    """一天做一份、清一次."""
    made: list[Path] = []
    for index, tables in enumerate(series):
        made.append(_day(data, index, tables))
        live = tables if tables is not None else FULL
        _tables(data / "amane.db", **live)
        apply_retention(data, TIGHT, now=FIRST_DAY + timedelta(days=index, hours=1), tz=UTC)
    return made


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(None, id="truncated"),
        pytest.param(NO_ACTORS, id="missing-table"),
        pytest.param({**FULL, "metadata": 0}, id="main-table-empty"),
        pytest.param({**FULL, "metadata": 60}, id="main-table-lost-40-percent"),
    ],
)
def test_last_complete_backup_survives_bad_ones(data: Path, broken: dict[str, int] | None) -> None:
    made = _daily(data, [FULL, FULL, FULL, FULL, broken, broken, broken])

    assert made[3].is_file()


@pytest.mark.parametrize("first", [None, {**FULL, "metadata": 0}], ids=["truncated", "main-table-empty"])
def test_first_backup_bad(data: Path, first: dict[str, int] | None) -> None:
    made = _daily(data, [first, FULL, FULL, FULL, FULL])

    assert made[-1].is_file()
    entry = next(e for e in plan_retention(data, TIGHT, tz=UTC).entries if e.item.path == made[-1])
    assert entry.verdict is br.Verdict.GOOD


def test_emptied_review_table_does_not_condemn_later_backups(data: Path) -> None:
    cleared = {**FULL, "reviews": 0}
    made = _daily(data, [FULL, FULL, FULL, FULL, cleared, cleared, cleared, cleared, cleared])
    now = FIRST_DAY + timedelta(days=9)

    plan = plan_retention(data, TIGHT, now=now, tz=UTC)

    by_path = {e.item.path: e for e in plan.entries}
    assert by_path[made[3]].pinned
    assert by_path[made[-1]].verdict is br.Verdict.GOOD
    (warning,) = [w for w in plan.warnings if w.code is br.WarningCode.DROPPED]
    assert (warning.table, warning.before, warning.after) == ("reviews", 10, 0)


def test_losing_four_percent_each_time_is_caught(data: Path) -> None:
    made = _daily(data, [{**FULL, "metadata": 100 - 4 * i} for i in range(11)])

    assert made[0].is_file(), "行数最多的那份"
    assert made[1].is_file(), "变少之前最后一份好的"
    plan = plan_retention(data, TIGHT, tz=UTC)
    assert next(e for e in plan.entries if e.item.path == made[-1]).verdict is br.Verdict.REDUCED


def test_table_removed_by_an_upgrade_is_not_missing(data: Path) -> None:
    for index in range(4):
        _day(data, index, FULL)
    upgraded = _day(data, 4, NO_ACTORS, version=2)
    _tables(data / "amane.db", **NO_ACTORS)  # 现用库也已升级

    plan = plan_retention(data, TIGHT, tz=UTC)
    apply_retention(data, TIGHT, now=NOW, tz=UTC)
    plan = plan_retention(data, TIGHT, now=NOW, tz=UTC)

    (entry,) = plan.entries
    assert (entry.item.path, entry.verdict) == (upgraded, br.Verdict.GOOD)
    assert plan.warnings == []


def test_pin_stays_until_confirmed(data: Path) -> None:
    less = {**FULL, "metadata": 60}
    made = _daily(data, [FULL, FULL, FULL, FULL, less, less, less, less])
    name = made[3].relative_to(data).as_posix()
    assert made[3].is_file()
    # 变少的那份没了, 钉子还在
    made[4].unlink()
    apply_retention(data, TIGHT, now=NOW, tz=UTC)
    assert made[3].is_file()

    assert not br.confirm_pin(data, made[-1].relative_to(data).as_posix(), TIGHT)
    assert br.confirm_pin(data, name, TIGHT)
    for index in (8, 9, 10):
        _day(data, index, less)
    result = apply_retention(data, TIGHT, now=NOW, tz=UTC)

    assert made[3] in result.deleted
    assert br.WarningCode.DROPPED not in _codes(result)


def test_fewer_than_three_complete_backups_deletes_nothing(data: Path) -> None:
    _tables(data / "amane.db", **FULL)  # 现用库缺主要表时一份都不删 (另有用例)
    made = [_day(data, 0, FULL), _day(data, 1, FULL)]

    result = apply_retention(data, TIGHT, now=NOW, tz=UTC)

    assert result.deleted == []
    assert all(p.is_file() for p in made)
    assert br.WarningCode.TOO_FEW_GOOD in _codes(result)
    made.append(_day(data, 2, FULL))
    assert apply_retention(data, TIGHT, now=NOW, tz=UTC).deleted == [made[1], made[0]]


def test_pinned_backups_over_the_size_cap_are_kept_and_reported(data: Path) -> None:
    less = {**FULL, "metadata": 60}
    made = [_day(data, i, FULL if i < 3 else less) for i in range(6)]
    tiny = RetentionPolicy(keep_last=1, keep_days=0, keep_weeks=0, max_total_gb=1e-9)

    result = apply_retention(data, tiny, now=NOW, tz=UTC)

    assert made[2].is_file()
    assert br.WarningCode.OVER_LIMIT in _codes(result)


def test_new_backup_is_registered_and_later_compared(data: Path) -> None:
    made = backup_sqlite_database(data / "amane.db", label="t")
    assert made is not None
    manifest = br.manifest_path(made)
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["rows"] == {"t": 1}
    assert saved["sha256"] == br.check_backup(made).sha256
    with closing(sqlite3.connect(made)) as conn:
        conn.execute("INSERT INTO t VALUES (2)")
        conn.commit()

    apply_retention(data, TIGHT, now=datetime.now(UTC) + timedelta(hours=1))

    (entry,) = plan_retention(data, TIGHT).entries
    assert entry.checked is br.CheckState.BAD


def test_manifest_goes_with_its_backup(data: Path) -> None:
    _tables(data / "amane.db", **FULL)
    made = [_day(data, i, FULL) for i in range(4)]
    br.write_manifest(made[0], br.check_backup(made[0]))
    orphan = data / BACKUP_DIRNAME / "amane.db.pre-y-20260101T100000Z.bak.json"
    orphan.write_text("{}", encoding="utf-8")
    _age(orphan)

    apply_retention(data, TIGHT, now=NOW, tz=UTC)

    assert not made[0].exists() and not br.manifest_path(made[0]).exists()
    assert not orphan.exists()


def test_backup_with_other_row_counts_than_the_source_is_rejected(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_new, "row_counts", lambda _conn: {"t": 2})
    with pytest.raises(RuntimeError, match="完整性检查"):
        backup_sqlite_database(data / "amane.db", label="t")
    assert not list(data.glob("*.bak*"))


def test_source_counts_and_backup_are_the_same_instant(tmp_path: Path) -> None:
    source = _db(tmp_path / "a.db")
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")

    class Racing(sqlite3.Connection):
        def backup(self, target: sqlite3.Connection, **kwargs: object) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
            with closing(sqlite3.connect(source)) as other:
                other.execute("INSERT INTO t VALUES (2)")
                other.commit()
            super().backup(target)

    with closing(sqlite3.connect(source, factory=Racing)) as src, closing(sqlite3.connect(tmp_path / "b")) as dst:
        rows = backup_new.copy_counted(src, dst)
        assert dst.execute("SELECT count(*) FROM t").fetchone() == (rows["t"],) == (1,)
