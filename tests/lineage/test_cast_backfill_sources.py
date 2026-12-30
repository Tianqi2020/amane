"""(fork) Q336 补记读取器: 跨库取任务、时刻 t 取快照、共演时间线、备份跳过、只读."""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amane.lineage import cast_backfill_sources as src
from amane.lineage.recompute import pack_detail
from amane.sources.store import encode_payload

MAIN_SCHEMA = """
CREATE TABLE tasks (id INTEGER PRIMARY KEY, type TEXT, status TEXT, payload JSON, result JSON, created_at TEXT,
    finished_at TEXT, root_task_id INTEGER, group_id INTEGER);
CREATE TABLE costar_records (id INTEGER PRIMARY KEY, metadata_id INTEGER, name TEXT, status TEXT, reason TEXT,
    sources JSON, written JSON, updated_at TEXT, basis TEXT);
CREATE TABLE actors (id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);
CREATE TABLE actor_corrections (id INTEGER PRIMARY KEY, batch_id TEXT, actor_id INTEGER, kind TEXT, target TEXT,
    old_value JSON, new_value JSON, reason TEXT, evidence JSON, applied_by TEXT, created_at TEXT, reverted_at TEXT);
"""

OLD_BACKUP = "amane.db.pre-restart-20261213T2222Z.bak"
NEW_BACKUP = "amane.db.pre-migrate-daily-20261227T104934335179Z.bak"


def _main(path: Path, tasks: list[tuple], costar: str | None, actor: str, corrections: int = 0) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(MAIN_SCHEMA)
    conn.executemany("INSERT INTO tasks VALUES (?, ?, 'DONE', ?, ?, ?, NULL, ?, NULL)", tasks)
    if costar:
        conn.execute(
            "INSERT INTO costar_records VALUES (1, 9, 'しじみ', ?, 'single_source', '[\"avbase\"]', '{}', NULL, NULL)",
            (costar,),
        )
    conn.execute("INSERT INTO actors VALUES (797, ?, '2026-12-01 00:00:00')", (actor,))
    if corrections:
        conn.execute(
            "INSERT INTO actor_corrections VALUES (1, 'b1', 797, 'split', 'x', 'null', 'null', 'why', '{\"a\": 1}', "
            "'actor_split', '2026-12-13 01:00:00', NULL)"
        )
    conn.commit()
    conn.close()


def _task(task_id: int, created: str, result: dict | None, *, root: int | None = None, payload: dict | None = None):
    return (
        task_id,
        "SCRAPE",
        json.dumps(payload or {}),
        None if result is None else json.dumps(result),
        created,
        root,
    )


def _sources(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE snapshots (id INTEGER PRIMARY KEY, subject_kind TEXT, subject_key TEXT, metadata_id INTEGER, "
        "site_key TEXT, detail_url TEXT, fetched_at TEXT, created_at TEXT, superseded_at TEXT, source TEXT, payload BLOB)"
    )
    rows = [
        # id, kind, key, site, fetched, created, superseded, source, actors
        (1, "movie", "AB-1", "avbase", "12-14T00", "12-14T00", "12-20T00", "scrape", ["a"]),
        (2, "movie", "AB-1", "avbase", "12-20T00", "12-20T00", None, "scrape", ["b"]),
        # 回填行: 写入时间晚于它被取代的时间
        (3, "movie", "AB-1", "javbus", "12-10T00", "12-15T00", "12-13T00", "backfill", ["c"]),
        # 重新解析: 抓取时间早, 写入前不存在
        (4, "movie", "AB-1", "javdb", "12-14T00", "12-26T00", None, "reparse", ["d"]),
        (5, "actor", "797", "javdb", "12-14T00", "12-14T00", None, "scrape", ["e"]),
    ]
    for row_id, kind, key, site, fetched, created, superseded, source, actors in rows:
        _, blob = encode_payload({"actors": actors})
        conn.execute(
            "INSERT INTO snapshots VALUES (?, ?, ?, NULL, ?, '', ?, ?, ?, ?, ?)",
            (
                row_id,
                kind,
                key,
                site,
                f"2026-{fetched}:00:00+00:00",
                f"2026-{created}:00:00+00:00",
                f"2026-{superseded}:00:00+00:00" if superseded else None,
                source,
                blob,
            ),
        )
    conn.commit()
    conn.close()


def _lineage(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE recompute_results (id INTEGER PRIMARY KEY, run_id TEXT, metadata_id INTEGER, number TEXT, "
        "variant TEXT, status TEXT, changed_fields TEXT, detail BLOB, created_at TEXT)"
    )
    detail = pack_detail({"actors": {"before": ["a"], "after": []}}, extra={"costar_changes": ["+x|single_source"]})
    conn.execute(
        "INSERT INTO recompute_results VALUES (1, 'r1', 9, 'AB-1', '', 'differs', '[\"actors\"]', ?, "
        "'2026-12-30T00:00:00+00:00')",
        (detail,),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / "backups").mkdir()
    _main(
        tmp_path / OLD_BACKUP,
        [
            _task(
                5, "2026-12-13 00:00:00", {"actor_sources": {"しじみ": ["avbase"]}}, root=4, payload={"offline": True}
            ),
            _task(4, "2026-12-13 00:00:00", {"run_id": "r1"}, root=4),
            _task(7, "2026-12-13 00:00:00", {"old": True}),
        ],
        "PENDING",
        "持田茜",
        corrections=1,
    )
    # 同号的另一个任务 (清过任务后号被重用)
    _main(tmp_path / "backups" / NEW_BACKUP, [_task(7, "2026-12-25 00:00:00", {"new": True})], "ADOPTED", "持田茜")
    _main(tmp_path / "amane.db", [_task(5, "2026-12-13 00:00:00", None, root=4)], "ADOPTED", "乙")
    _sources(tmp_path / "sources.db")
    _lineage(tmp_path / "lineage.db")
    (tmp_path / "amane.db.broken-20261220T0000Z.bak").write_bytes(b"not a database" * 100)
    return tmp_path


def _hashes(folder: Path) -> dict[str, str]:
    return {
        str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.rglob("*")
        if p.is_file() and not p.name.endswith(("-wal", "-shm"))
    }


def _at(day: int) -> datetime:
    return datetime(2026, 12, day, 12, tzinfo=UTC)


def test_backups_ordered_and_unreadable_reported(data_dir: Path) -> None:
    found, skipped = src.discover_backups(data_dir)
    assert [b.name for b in found] == [OLD_BACKUP, NEW_BACKUP]
    assert found[0].first_task_at == datetime(2026, 12, 13, tzinfo=UTC)
    assert [s.path.name for s in skipped] == ["amane.db.broken-20261220T0000Z.bak"]
    assert "DatabaseError" in skipped[0].reason


def test_backup_with_pending_wal_skipped(data_dir: Path) -> None:
    (data_dir / f"{OLD_BACKUP}-wal").write_bytes(b"x")
    found, skipped = src.discover_backups(data_dir)
    assert [b.name for b in found] == [NEW_BACKUP]
    assert any("WAL" in s.reason for s in skipped)


def test_task_from_backup_with_root(data_dir: Path) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        task = sources.task_result(5, _at(14))
        assert task is not None
        assert task.ref == f"task_result:5@{OLD_BACKUP}"  # 现库那份没有结果
        assert task.actor_sources == {"しじみ": ["avbase"]}
        assert task.offline
        assert task.root is not None and task.root.task_id == 4
        assert task.run_id == "r1"
        assert not task.conflicting
        assert sources.task_result(999) is None


def test_reused_task_id_picked_by_time(data_dir: Path) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        old = sources.task_result(7, _at(14))
        new = sources.task_result(7, _at(26))
        assert old is not None and old.result == {"old": True}
        assert new is not None and new.result == {"new": True} and new.conflicting


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (11, {"javbus": ["c"]}),
        (13, {}),
        (15, {"avbase": ["a"]}),
        (21, {"avbase": ["b"]}),
        (27, {"avbase": ["b"], "javdb": ["d"]}),
    ],
)
def test_movie_snapshots_at(data_dir: Path, day: int, expected: dict[str, list[str]]) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        assert {s.site_key: s.payload["actors"] for s in sources.movie_snapshots("AB-1", _at(day))} == expected


def test_snapshot_boundaries(data_dir: Path) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        edge = datetime(2026, 12, 20, tzinfo=UTC)
        assert [s.snapshot_id for s in sources.movie_snapshots("AB-1", edge, site_key="avbase")] == [2]
        assert [s.payload["actors"] for s in sources.actor_snapshots(797, _at(14))] == [["e"]]
        assert sources.actor_snapshots(797, _at(13)) == []


def test_costar_timeline_and_actor_records(data_dir: Path) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        assert sources.costar_keys() == [(9, "しじみ")]
        timeline = sources.costar_timeline(9, "しじみ")
        assert [p.found_in for p in timeline.points] == [OLD_BACKUP, NEW_BACKUP, "amane.db"]
        (change,) = timeline.changes
        assert (change.earlier.found_in, change.later.found_in) == (OLD_BACKUP, NEW_BACKUP)
        assert "PENDING → ADOPTED" in change.description
        (rename,) = sources.actor_renames()
        assert (rename.old_name, rename.new_name, rename.later_at) == ("持田茜", "乙", None)
        (correction,) = sources.actor_corrections(kinds=["split", "unmerge"])
        assert correction.found_in == OLD_BACKUP and correction.evidence == {"a": 1}


def test_recompute_detail(data_dir: Path) -> None:
    with src.CastBackfillSources(data_dir) as sources:
        (result,) = sources.recompute_results(number="AB-1")
        assert result.detail["costar_changes"] == ["+x|single_source"]
        assert result.changed_fields == ("actors",)
        assert result.ref == "recompute:r1"
        with pytest.raises(ValueError, match="至少给一个"):
            sources.recompute_results()


def test_missing_side_database_reported(data_dir: Path) -> None:
    (data_dir / "sources.db").rename(data_dir / "moved.db")
    with src.CastBackfillSources(data_dir) as sources:
        assert sources.movie_snapshots("AB-1", _at(15)) == []
        assert any(s.path.name == "sources.db" for s in sources.skipped)


def test_nothing_is_written(data_dir: Path) -> None:
    before = _hashes(data_dir)
    with src.CastBackfillSources(data_dir) as sources:
        sources.task_result(5, _at(14))
        sources.movie_snapshots("AB-1", _at(15), metadata_id=9)
        sources.actor_snapshots(797, _at(15))
        sources.costar_timeline(9, "しじみ")
        sources.actor_corrections()
        sources.actor_renames()
        sources.recompute_results(metadata_id=9)
    assert _hashes(data_dir) == before
