"""scripts/audit_actor_identity.py: 默认只读出报告; --apply 只做指明的改动, 可重复执行; 别名对同片共演判错挂."""

import csv
import json
import sqlite3
from pathlib import Path

import pytest

from scripts import audit_actor_identity as audit

from ..schema_template import copy_schema
from .gate import GATE, connect

_NOW = "2026-12-01 00:00:00"


def _add_actor(con: sqlite3.Connection, actor_id: int, name: str, *, raw: dict | None = None, **cols: object) -> None:
    columns = {"id": actor_id, "name": name, "created_at": _NOW, "updated_at": _NOW, "match_key": name}
    columns.update(cols)
    columns["raw"] = json.dumps(raw or {})
    con.execute(
        f"INSERT INTO actors ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
        list(columns.values()),
    )


def _add_alias(con: sqlite3.Connection, actor_id: int, name: str, position: int = 0) -> None:
    con.execute(
        "INSERT INTO actor_aliases (actor_id, name, position, created_at, updated_at, match_key) VALUES (?,?,?,?,?,?)",
        (actor_id, name, position, _NOW, _NOW, name),
    )


def _add_film(
    con: sqlite3.Connection, film_id: int, number: str, actor_ids: list[int], raw: dict | None = None
) -> None:
    con.execute(
        "INSERT INTO metadata (id, number, created_at, updated_at, release, raw) VALUES (?,?,?,?,?,?)",
        (film_id, number, _NOW, _NOW, "2020-01-01", json.dumps(raw or {})),
    )
    for position, actor_id in enumerate(actor_ids):
        con.execute("INSERT INTO metadata_actors VALUES (?,?,?)", (film_id, actor_id, position))


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "amane.db"
    copy_schema(db)
    with connect(db) as con:
        # 1: つぼみ 型 (minnano 页面是别人, 存档里没有作品列表, 名字孤立, 与另外两站冲突).
        _add_actor(
            con,
            1,
            "つぼみ",
            birthday="1993-11-11",
            height=150,
            field_sources=json.dumps({"birthday": "minnano", "height": "minnano"}),
            raw={
                "minnano": {"name": "真希瀬るな", "aliases": ["吉瀬晴美"], "birthday": "1993-11-11", "height": 150},
                "avbase": {"name": "つぼみ", "birthday": "1987-12-25", "height": 160},
                "wikipedia": {"name": "つぼみ", "birthday": "1987-12-25", "height": 160},
            },
        )
        _add_alias(con, 1, "吉瀬晴美")
        _add_film(con, 1, "AAA-001", [1])
        # 2, 3: 在同一部片共演, 却互相挂着对方的名字.
        _add_actor(con, 2, "甲")
        _add_actor(con, 3, "乙")
        _add_alias(con, 2, "乙")
        _add_film(con, 2, "BBB-001", [2, 3], raw={"dmm": {"actors": [{"name": "甲"}, {"name": "乙"}]}})
        # 6, 7: 同片并列, 但两个名字只在旧 NFO 的名单里 (不是同一来源快照的名单): 只是可能同一人.
        _add_actor(con, 6, "戊")
        _add_actor(con, 7, "己")
        _add_alias(con, 6, "己")
        _add_film(
            con,
            5,
            "EEE-001",
            [6, 7],
            raw={"local_nfo": {"actors": [{"name": "戊"}, {"name": "己"}]}, "dmm": {"actors": []}},
        )
        # 4, 5: 没有共演, 4 的站点作品列出了 5 的影片.
        _add_actor(
            con,
            4,
            "丙",
            raw={"sougouwiki": {"name": "丙", "film_numbers": ["CCC-001", "CCC-002"]}},
        )
        _add_actor(con, 5, "丁")
        _add_alias(con, 4, "丁")
        _add_film(con, 3, "CCC-001", [5])
        _add_film(con, 4, "CCC-002", [5])
        con.commit()
    return db


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh))[1:]


def _bytes(db: Path) -> bytes:
    with connect(db) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return db.read_bytes()


def test_report_is_read_only_and_flags_the_wrong_person(tmp_path: Path) -> None:
    db = _db(tmp_path)
    before = _bytes(db)
    out = tmp_path / "out"

    assert audit.main(["--db", str(db), "--out-dir", str(out)]) == 0

    assert _bytes(db) == before
    rows = _rows(out / "actor_identity_audit.csv")
    by_target = {(r[0], r[1]): r for r in rows}
    assert by_target[("つぼみ", "站点结果:minnano")][4].startswith("疑似错人")
    assert by_target[("つぼみ", "别名:吉瀬晴美")][5] == "删除"
    assert by_target[("つぼみ", "birthday")][5].startswith("回退为 1987-12-25")


def test_alias_from_unvouched_page_is_only_listed_for_review(tmp_path: Path) -> None:
    """来源页面只是主名没佐证 (没有作品证据): 列为待核实别名、给「人工确认」, 不给删除建议, 也不进修正."""
    db = tmp_path / "amane.db"
    copy_schema(db)
    with connect(db) as con:
        _add_actor(con, 8, "庚", raw={"sougouwiki": {"name": "辛", "aliases": ["壬"], "birthday": "1990-01-01"}})
        _add_alias(con, 8, "壬")
        con.commit()
    out = tmp_path / "out"

    report = audit.build_report(db)
    assert audit.main(["--db", str(db), "--out-dir", str(out)]) == 0

    assert report.stats["待核实别名"] == 1
    assert not any(fix.kind == "alias" for fix in report.fixes)
    row = {(r[0], r[1]): r for r in _rows(out / "actor_identity_audit.csv")}[("庚", "别名:壬")]
    assert row[4].startswith("待核实别名")
    assert row[5] == "人工确认"


def test_pairs_judged_by_shared_films_and_listed_works(tmp_path: Path) -> None:
    db = _db(tmp_path)
    out = tmp_path / "out"
    audit.main(["--db", str(db), "--out-dir", str(out)])

    pairs = {(r[0], r[2]): r for r in _rows(out / "actor_alias_pairs.csv")}
    assert pairs[("甲", "乙")][10].startswith("错挂")
    assert pairs[("甲", "乙")][5] == "1" and pairs[("甲", "乙")][6] == "BBB-001"
    assert pairs[("丙", "丁")][10].startswith("疑为同一人")
    # 并列在旧 NFO 名单里、或不在同一份来源名单里: 不是反证, 只是可能同一人, 交合并审核.
    assert pairs[("戊", "己")][10].startswith("疑为同一人")


def test_apply_deletes_only_what_was_asked_and_is_repeatable(tmp_path: Path) -> None:
    db = _db(tmp_path)
    out = tmp_path / "out"

    # 疑似错人与同片共演都需要显式打开, 单独 --apply 什么也不动.
    audit.main(["--db", str(db), "--out-dir", str(out), "--apply", *GATE])
    with connect(db) as con:
        assert con.execute("SELECT count(*) FROM actor_aliases").fetchone()[0] == 4
        assert con.execute("SELECT birthday FROM actors WHERE id = 1").fetchone() == ("1993-11-11",)

    for _ in range(2):
        audit.main(["--db", str(db), "--out-dir", str(out), "--apply", "--include-suspect", "--include-pairs", *GATE])
        with connect(db) as con:
            assert con.execute("SELECT name FROM actor_aliases ORDER BY actor_id").fetchall() == [("丁",), ("己",)]
            kinds = con.execute("SELECT kind, target FROM actor_corrections ORDER BY id").fetchall()
            assert ("alias", "吉瀬晴美") in kinds and ("field", "birthday") in kinds
            assert con.execute("SELECT count(*) FROM actor_corrections").fetchone()[0] == len(kinds)
            assert len({r[0] for r in con.execute("SELECT batch_id FROM actor_corrections")}) == 1  # 第二次没有新改动
            raw = json.loads(con.execute("SELECT raw FROM actors WHERE id = 1").fetchone()[0])
            assert raw["minnano"]["name"] == "真希瀬るな"  # 原始结果不动
            assert con.execute(
                "SELECT evidence FROM actor_identity_records WHERE actor_id = 1 AND site='minnano'"
            ).fetchone()
            assert con.execute("SELECT birthday, height FROM actors WHERE id = 1").fetchone() == ("1987-12-25", 160)
            assert json.loads(con.execute("SELECT field_sources FROM actors WHERE id = 1").fetchone()[0])["height"] in {
                "avbase",
                "wikipedia",
            }


def test_locked_fields_are_not_touched(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with connect(db) as con:
        con.execute("UPDATE actors SET locked_fields = ? WHERE id = 1", (json.dumps(["birthday", "aliases"]),))
    audit.main(["--db", str(db), "--out-dir", str(tmp_path / "o"), "--apply", "--include-suspect", *GATE])
    with connect(db) as con:
        assert con.execute("SELECT birthday FROM actors WHERE id = 1").fetchone() == ("1993-11-11",)
        assert ("吉瀬晴美",) in con.execute("SELECT name FROM actor_aliases WHERE actor_id = 1").fetchall()


def _batch(db: Path) -> str:
    with connect(db) as con:
        return con.execute("SELECT batch_id FROM actor_corrections ORDER BY id LIMIT 1").fetchone()[0]


def test_revert_restores_aliases_and_fields(tmp_path: Path) -> None:
    db = _db(tmp_path)
    out = tmp_path / "o"
    audit.main(["--db", str(db), "--out-dir", str(out), "--apply", "--include-suspect", "--include-pairs", *GATE])
    audit.main(["--db", str(db), "--out-dir", str(out), "--revert", "--batch", _batch(db), *GATE])
    with connect(db) as con:
        assert sorted(r[0] for r in con.execute("SELECT name FROM actor_aliases")) == sorted(
            ["丁", "乙", "己", "吉瀬晴美"]
        )
        assert con.execute("SELECT birthday, height FROM actors WHERE id = 1").fetchone() == ("1993-11-11", 150)
        assert con.execute("SELECT count(*) FROM actor_corrections WHERE reverted_at IS NULL").fetchone()[0] == 0


def test_revert_skips_values_changed_since(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """还原前当前值已不是当时写入的值 (之后又被改过): 跳过并报告, 不覆盖."""
    db = _db(tmp_path)
    out = tmp_path / "o"
    audit.main(["--db", str(db), "--out-dir", str(out), "--apply", "--include-suspect", *GATE])
    with connect(db) as con:
        con.execute("UPDATE actors SET birthday = '2001-01-01' WHERE id = 1")
    audit.main(["--db", str(db), "--out-dir", str(out), "--revert", "--batch", _batch(db), *GATE])
    with connect(db) as con:
        assert con.execute("SELECT birthday FROM actors WHERE id = 1").fetchone() == ("2001-01-01",)
        assert ("吉瀬晴美",) in con.execute("SELECT name FROM actor_aliases WHERE actor_id = 1").fetchall()
    assert "当前值已不是当时写入的值" in capsys.readouterr().out


@pytest.mark.parametrize("action", [["--apply", "--include-suspect"], ["--revert", "--batch", "x"]])
def test_writing_needs_operator_and_approval(tmp_path: Path, action: list[str]) -> None:
    db = _db(tmp_path)
    before = _bytes(db)
    args = ["--db", str(db), "--out-dir", str(tmp_path / "o"), *action]
    for extra in ([], GATE[:2], GATE[2:]):
        with pytest.raises(SystemExit):
            audit.main([*args, *extra])
    assert _bytes(db) == before
    assert not (tmp_path / "backups").exists() and not (tmp_path / "o").exists()


def test_apply_backs_up_and_records_the_operator(tmp_path: Path) -> None:
    db = _db(tmp_path)
    audit.main(["--db", str(db), "--out-dir", str(tmp_path / "o"), "--apply", *GATE])
    assert len(list((tmp_path / "backups").glob("amane.db.pre-migrate-script-*.bak"))) == 1
    with connect(db) as con:
        rows = con.execute("SELECT operator, path, status, approval FROM operation_log").fetchall()
    [(operator, path, status, approval)] = rows
    assert (operator, status, approval) == ("api:测试", 200, "测试用的同意原话")
    assert path.startswith("scripts/audit_actor_identity.py --apply [完成; 备份 amane.db.pre-migrate-script-")
    assert "批次 " in path


def test_q468_apply_without_the_gate_arguments_writes_nothing(tmp_path: Path) -> None:
    db = _db(tmp_path)
    before = _bytes(db)
    with pytest.raises(SystemExit):
        audit.main(["--db", str(db), "--out-dir", str(tmp_path / "o"), "--apply", "--include-suspect"])
    assert _bytes(db) == before
