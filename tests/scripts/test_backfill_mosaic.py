"""scripts/backfill_mosaic.py: dry-run 只列出, --apply 只改 mosaic 为空的行, 可重复执行."""

import sqlite3
from pathlib import Path

import pytest

from amane.library.journal import ChangeJournal, JournalOp
from scripts import backfill_mosaic

from ..schema_template import copy_schema
from .gate import GATE, connect


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    (old_dir / "AAA-001-leaked.mp4").write_bytes(b"v")  # 旧文件名带标记
    (old_dir / "BBB-002.mp4").write_bytes(b"v")  # 旧文件名无标记, 旧 NFO 标破解: 旧 NFO 不认, 不回填
    (old_dir / "BBB-002.nfo").write_text("<movie><tag>破解</tag></movie>", encoding="utf-8")
    (old_dir / "CCC-003.mp4").write_bytes(b"v")  # 什么标记都没有
    db = tmp_path / "amane.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE media_files (id INTEGER PRIMARY KEY, path TEXT, mosaic TEXT)")
        con.executemany(
            "INSERT INTO media_files VALUES (?, ?, ?)",
            [
                (1, "/lib/AAA-001/AAA-001.mp4", None),
                (2, "/lib/BBB-002/BBB-002.mp4", None),
                (3, "/lib/CCC-003/CCC-003.mp4", None),
                (4, "/lib/DDD-004/DDD-004.mp4", "UNCENSORED"),  # 已有值不动
                (5, "/lib/EEE-005/EEE-005.mp4", None),  # 账本里没有
            ],
        )
    journal = ChangeJournal(tmp_path / "journal" / "journal.jsonl")
    journal.set_active(True)
    for media_id, name in [(1, "AAA-001-leaked.mp4"), (2, "BBB-002.mp4"), (3, "CCC-003.mp4"), (4, "DDD-004.mp4")]:
        seq = journal.begin(
            JournalOp.MEDIA_PATH, path=old_dir / name, dest=f"/lib/x/{name}", media_file_id=media_id, library_id=1
        )
        journal.done(seq, ok=True)
    return db, journal.path  # type: ignore[return-value]


def _marks(db: Path) -> dict[int, str | None]:
    with sqlite3.connect(db) as con:
        return dict(con.execute("SELECT id, mosaic FROM media_files").fetchall())


def test_dry_run_then_apply_is_idempotent(tmp_path: Path) -> None:
    db, journal = _setup(tmp_path)
    changes = backfill_mosaic.plan(db, journal)
    assert [(c.media_id, c.mosaic.name, c.source) for c in changes] == [
        (1, "LEAKED", "filename"),
    ]

    before = _marks(db)
    assert backfill_mosaic.main(["--db", str(db), "--journal", str(journal)]) == 0  # 默认 dry-run
    assert _marks(db) == before

    assert backfill_mosaic.apply(db, changes) == 1
    assert _marks(db) == {1: "LEAKED", 2: None, 3: None, 4: "UNCENSORED", 5: None}
    assert backfill_mosaic.plan(db, journal) == []  # 再跑没有可改的
    assert backfill_mosaic.apply(db, changes) == 0


def test_cli_apply_needs_the_gate_then_backs_up_and_records(tmp_path: Path) -> None:
    db = tmp_path / "amane.db"
    copy_schema(db)
    journal = tmp_path / "journal.jsonl"
    args = ["--db", str(db), "--journal", str(journal), "--apply"]
    for extra in ([], GATE[:2], GATE[2:]):
        with pytest.raises(SystemExit):
            backfill_mosaic.main([*args, *extra])
    # 没有要改的行: 不备份、不记录
    assert backfill_mosaic.main([*args, *GATE]) == 0
    assert not (tmp_path / "backups").exists()
    with connect(db) as con:
        assert con.execute("SELECT count(*) FROM operation_log").fetchone() == (0,)


def test_cli_apply_writes_through_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "amane.db"
    copy_schema(db)
    change = backfill_mosaic.Change(1, "/lib/a.mp4", "/old/a-leaked.mp4", backfill_mosaic.Mosaic.LEAKED, "filename")
    monkeypatch.setattr(backfill_mosaic, "plan", lambda *_: [change])
    assert backfill_mosaic.main(["--db", str(db), "--journal", str(tmp_path / "j"), "--apply", *GATE]) == 0
    assert len(list((tmp_path / "backups").glob("amane.db.pre-migrate-script-*.bak"))) == 1
    with connect(db) as con:
        rows = con.execute("SELECT operator, path, status FROM operation_log").fetchall()
    [(operator, path, status)] = rows
    assert (operator, status) == ("api:测试", 200)
    assert path.startswith("scripts/backfill_mosaic.py --apply [完成; 备份 amane.db.pre-migrate-script-")
    assert path.endswith("; 改 0 行]")
