"""scripts/restore_raw_from_backup.py: 空跑只出清单; --apply 把备份里现库没有的站放回并标来源; 身份排除的默认不放."""

from __future__ import annotations

import json
import shutil
from typing import TYPE_CHECKING

from scripts import restore_raw_from_backup as restore

from ..schema_template import copy_schema
from .gate import GATE, connect

if TYPE_CHECKING:
    from pathlib import Path

_NOW = "2026-12-01 00:00:00"
_AFTER = "2026-12-11 00:00:00.000000"  # 晚于备份时间 (文件名里是 12-10)


def _put(db: Path, mid: int, number: str, raw: dict, tasks: list[dict] | None = None) -> None:
    with connect(db) as con:
        con.execute(
            "INSERT INTO metadata (id, number, created_at, updated_at, raw, poster_urls, thumb_urls, extrafanart_urls,"
            " scores, actors, tags, locked_fields) VALUES (?,?,?,?,?,'[]','[]','{}','{}','[]','[]','[]')",
            (mid, number, _NOW, _NOW, json.dumps(raw)),
        )
        for i, result in enumerate(tasks or []):
            con.execute(
                "INSERT INTO tasks (type, status, payload, result, created_at, started_at, finished_at, retries, priority) VALUES ('SCRAPE','DONE','{}',?,?,?,?,0,0)",
                (json.dumps({"metadata_id": mid, **result}), _NOW, _AFTER, _AFTER),
            )
            del i


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    bak, db = tmp_path / "amane.db.pre-migrate-abc-20261210T050648Z.bak", tmp_path / "amane.db"
    copy_schema(bak)
    copy_schema(db)
    snap = {"title": "old"}
    _put(bak, 1, "AAA-001", {"javdb": snap, "dmm": {"title": "d"}, "r18dev:jp": {"title": "j"}})
    _put(bak, 2, "BBB-002", {"javdb": snap})
    _put(
        db,
        1,
        "AAA-001",
        {"dmm": {"title": "d"}},
        [
            {
                "failed_sites": ["javdb", "r18dev:jp"],
                "outcomes": [{"site": "javdb", "outcome": "failed", "reason": "login_required"}],
            }
        ],
    )
    # 排除发生在较早的一次刮削, 最近一次没提到它: 仍要判为排除 (扫备份之后的全部任务).
    _put(
        db,
        2,
        "BBB-002",
        {},
        [{"excluded_sources": [{"site": "javdb", "reason": "x"}], "failed_sites": []}, {"failed_sites": []}],
    )
    _put(bak, 3, "CCC-003", {"javdb": snap})
    _put(db, 3, "CCC-003", {})  # 备份之后没有刮削记录: 默认不恢复
    return db, bak


def test_dry_run_lists_and_does_not_write(tmp_path: Path) -> None:
    db, bak = _setup(tmp_path)
    before = db.read_bytes()
    assert restore.main(["--db", str(db), "--backup", str(bak), "--out-dir", str(tmp_path / "o")]) == 0
    assert db.read_bytes() == before
    rows = (tmp_path / "o" / "restore_raw_candidates.csv").read_text(encoding="utf-8-sig").splitlines()
    assert any(",javdb," in r and "failed" in r and "login_required" in r for r in rows)
    assert any("BBB-002" in r and "excluded" in r for r in rows)
    assert any("CCC-003" in r and "no_task" in r for r in rows)


def test_apply_restores_with_provenance_and_skips_excluded(tmp_path: Path) -> None:
    db, bak = _setup(tmp_path)
    args = ["--db", str(db), "--backup", str(bak), "--out-dir", str(tmp_path / "o"), "--apply", *GATE]
    assert restore.main(args) == 0
    with connect(db) as con:
        raw1 = json.loads(con.execute("SELECT raw FROM metadata WHERE id=1").fetchone()[0])
        raw2 = json.loads(con.execute("SELECT raw FROM metadata WHERE id=2").fetchone()[0])
    assert set(raw1) == {"dmm", "javdb", "r18dev:jp"}
    mark = raw1["javdb"].pop(restore.RESTORED_MARK)
    assert raw1["javdb"] == {"title": "old"}
    assert mark["backup"] == bak.name
    assert mark["backup_at"].startswith("2026-12-10T05:06:48")
    assert raw2 == {}  # 身份排除的不放回
    with connect(db) as con:
        assert json.loads(con.execute("SELECT raw FROM metadata WHERE id=3").fetchone()[0]) == {}  # no_task 默认不放
    # 可重复执行: 第二次没有候选.
    shutil.copy2(db, tmp_path / "again.db")
    assert restore.main(args) == 0


def test_apply_changes_only_raw_and_refuses_when_scrape_is_active(tmp_path: Path) -> None:
    import pytest

    db, bak = _setup(tmp_path)
    with connect(db) as con:
        con.execute("UPDATE metadata SET title='T', rating=7.5 WHERE id=1")
        before = con.execute(
            "SELECT updated_at, title, rating, scores, actors, tags FROM metadata WHERE id=1"
        ).fetchone()
        con.execute(
            "INSERT INTO tasks (type, status, payload, created_at, retries, priority) VALUES ('SCRAPE','RUNNING','{}',?,0,0)",
            (_AFTER,),
        )
    args = ["--db", str(db), "--backup", str(bak), "--out-dir", str(tmp_path / "o"), "--apply", *GATE]
    with pytest.raises(SystemExit):
        restore.main(args)
    with connect(db) as con:
        con.execute("UPDATE tasks SET status='DONE'")
        con.commit()
    assert restore.main(args) == 0
    with connect(db) as con:
        after = con.execute(
            "SELECT updated_at, title, rating, scores, actors, tags FROM metadata WHERE id=1"
        ).fetchone()
    assert after == before


def test_apply_needs_the_gate_and_records_it(tmp_path: Path) -> None:
    import pytest

    db, bak = _setup(tmp_path)
    args = ["--db", str(db), "--backup", str(bak), "--out-dir", str(tmp_path / "o"), "--apply"]
    before = db.read_bytes()
    with pytest.raises(SystemExit):
        restore.main(args)
    assert db.read_bytes() == before and not (tmp_path / "backups").exists()
    assert restore.main([*args, *GATE]) == 0
    assert len(list((tmp_path / "backups").glob("amane.db.pre-migrate-script-*.bak"))) == 1
    with connect(db) as con:
        rows = con.execute("SELECT operator, path, status FROM operation_log").fetchall()
    [(operator, path, status)] = rows
    assert (operator, status) == ("api:测试", 200)
    assert path.startswith(f"scripts/restore_raw_from_backup.py --apply --backup {bak.name} [完成; 备份 ")
    assert "放回 " in path
