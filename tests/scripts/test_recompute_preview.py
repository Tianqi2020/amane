"""scripts/recompute_preview.py: 两侧重算结果归类成 data-change 清单."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alembic.script import ScriptDirectory

from amane.aggregate.models import AggregatedMetadata
from amane.lineage import image_drift as drift
from scripts import recompute_preview as preview


def film(changed: dict[str, tuple[Any, Any]], *, adopted: bool = True, **more: Any) -> dict[str, Any]:
    return {
        "number": "ABC-001",
        "variant": "",
        "status": "differs",
        "changed": list(changed),
        "detail": {name: {"stored": old, "candidate": new} for name, (old, new) in changed.items()},
        "adopted": adopted,
        **more,
    }


def test_rows_are_split_by_which_code_changes_them() -> None:
    base = film({"title": ("旧", "新"), "runtime": (100, 90), "studio": ("S", "T")})
    pr = film({"title": ("旧", "新"), "runtime": (100, 120), "release": (None, "2020-01-01")})

    rows, images, only_base = preview.film_rows({"1": base}, {"1": pr}, {"1": ["rule-a"]})

    assert {r["field"]: r["category"] for r in rows} == {
        "title": preview.BOTH_SAME,
        "runtime": preview.BOTH_DIFFER,
        "release": preview.ONLY_PR,
    }
    assert [r["field"] for r in only_base] == ["studio"]
    assert not images
    by_field = {r["field"]: r for r in rows}
    assert (by_field["release"]["before"], by_field["release"]["after"]) == ("", "2020-01-01")
    assert "基线会改成 90" in by_field["runtime"]["reason"]
    assert "rule-a" in by_field["release"]["reason"]


def test_held_and_unchanged_films_are_not_listed() -> None:
    held = film({"title": ("旧", "")}, adopted=False)
    same = film({"title": ("旧", "新")}) | {"status": "same"}

    rows, _, only_base = preview.film_rows({}, {"1": held, "2": same}, {})

    assert not rows
    assert not only_base


def test_differences_waiting_on_the_model_are_listed_apart() -> None:
    later = {"changed": ["tags"], "detail": {"tags": {"stored": ["甲"], "candidate": []}}, "extra": {}}
    pr = film({}, adopted=False, status="needs_model", after_model=later)
    base = film({"tags": (["甲"], []), "runtime": (100, 90)})

    rows, _, only_base = preview.film_rows({"1": base}, {"1": pr}, {})

    assert [(r["field"], r["category"]) for r in rows] == [("tags", preview.AFTER_MODEL)]
    assert [r["field"] for r in only_base] == ["runtime"]


def test_masked_text_fields_are_not_counted_as_waiting() -> None:
    def comparison(changed: list[str]) -> SimpleNamespace:
        names = ("identity_marks", "stale_costars", "legacy_reviews", "edition_reviews", "costar_changes")
        return SimpleNamespace(
            changed=changed,
            detail={n: {"stored": "a", "candidate": "b"} for n in changed},
            source_changes={},
            unmask_missing={},
            **{n: [] for n in names},
        )

    blocked, full = comparison([]), comparison(["title", "tags"])

    assert preview.unblocked_changes(blocked, comparison(["title"]), ("title",)) == {}
    assert preview.unblocked_changes(blocked, full, ("title",))["changed"] == ["tags"]
    del blocked.edition_reviews, full.edition_reviews  # 基线代码的比对结果没有这一项
    assert preview.unblocked_changes(blocked, full, ("title",))["changed"] == ["tags"]


def test_image_rows_do_not_claim_the_result() -> None:
    pr = film({"thumb_urls": ("http://a/1.jpg", "http://b/2.jpg")}, images={"thumb_urls": "换首张"})

    rows, images, _ = preview.film_rows({}, {"1": pr}, {})

    assert rows[0]["after"] == "(联网重做图片后才知道; 现算候选: http://b/2.jpg)"
    assert rows[0]["reason"].startswith("换首张")
    assert [i["kind"] for i in images] == ["换首张"]


def test_changes_outside_compared_fields_are_listed() -> None:
    pr = film({}, extra={"costar_changes": ["甲|"], "source_changes": {"plot": {"stored": "a", "candidate": "b"}}})

    rows, _, _ = preview.film_rows({}, {"1": pr}, {})

    assert {r["field"] for r in rows} == {"costars", "field_sources.plot"}


def test_series_bookkeeping_is_counted_not_listed() -> None:
    work = dict.fromkeys((*preview.SERIES_COLUMNS, *preview.SERIES_BOOKKEEPING))
    work |= {"catalog_id": 3, "number": "ABC-001", "official_release": "2020-01-01"}
    before = {"1": work, "2": work | {"number": "ABC-002"}}
    after = {"1": work | {"official_release": None}, "2": before["2"] | {"kind_version": 6}}

    changes, bookkeeping = preview.series_changes(before, after)
    rows, only_base = preview.series_rows({}, changes)

    assert bookkeeping == 1
    assert not only_base
    assert rows == [
        {
            "target": "系列清单 3 ABC-001",
            "field": "official_release",
            "before": "2020-01-01",
            "after": "",
            "reason": preview.CATEGORY_TEXT[preview.ONLY_PR],
            "category": preview.ONLY_PR,
        }
    ]


def test_split_ids_covers_every_film_once() -> None:
    parts = preview.split_ids(list(range(10, 21)), 4)

    assert sorted(i for part in parts for i in part) == list(range(10, 21))
    assert {len(part) for part in parts} <= {2, 3}
    assert preview.split_ids([1, 2], 4) == [[1], [2]]
    assert preview.split_ids([], 4) == []


def test_merged_shards_equal_unsharded() -> None:
    ids = [2, 3, 5, 7, 11, 13, 17]
    whole = {str(i): film({"title": ("旧", f"新{i}")}) for i in ids}
    parts = [{str(i): whole[str(i)] for i in part} for part in preview.split_ids(ids, 3)]

    merged = preview.merge_films(parts)

    assert list(merged.items()) == list(whole.items())
    assert preview.film_rows(whole, merged, {}) == preview.film_rows(whole, whole, {})
    with pytest.raises(ValueError, match="重复"):
        preview.merge_films([parts[0], parts[0]])


class FakeRunner(preview.Runner):
    def __init__(self, run_dir: Path) -> None:
        super().__init__(run_dir, run_dir / "config.toml")
        self.batches: list[list[preview.Call]] = []

    def together(self, calls: Any) -> list[Any]:
        self.batches.append(list(calls))
        return [{str(i): {"side": c.side} for i in c.args["ids"]} if c.op == "movies" else None for c in calls]


@pytest.mark.parametrize(("shards", "reparse"), [(1, []), (3, []), (3, ["site"])])
def test_both_sides_run_together_on_their_own_copies(tmp_path: Path, shards: int, reparse: list[str]) -> None:
    data = tmp_path / "data"
    data.mkdir()
    child = FakeRunner(tmp_path)
    srcs = {"base": tmp_path / "b", "pr": tmp_path / "p"}

    results = preview.run_movies(
        child, srcs, data, [1, 2, 3, 4, 5], rules=["r"], reparse=reparse, narrowed=False, shards=shards
    )

    movies = child.batches[-1]
    assert len(movies) == 2 * shards
    assert len({c.data_dir for c in movies}) == 2 * shards
    assert all(c.data_dir.is_dir() for c in movies)
    assert all(c.args["narrowed"] is (shards > 1) for c in movies)
    assert [list(results[side]) for side in ("base", "pr")] == [["1", "2", "3", "4", "5"]] * 2
    assert {f["side"] for f in results["base"].values()} == {"base"}
    assert [[c.op for c in batch] for batch in child.batches[:-1]] == ([["reparse"] * 2] if reparse else [])


def test_a_failed_child_fails_the_whole_run(tmp_path: Path) -> None:
    child = preview.Runner(tmp_path, tmp_path / "config.toml")
    calls = [preview.Call("pr", tmp_path, tmp_path, "nope", label=f"{n}/2") for n in (1, 2)]

    with pytest.raises(SystemExit, match=r"01-pr-nope-1of2 .*02-pr-nope-2of2"):
        child.together(calls)


def test_children_run_together_and_return_in_call_order(tmp_path: Path) -> None:
    child = preview.Runner(tmp_path, tmp_path / "config.toml")
    src = preview.REPO_ROOT / "src"

    first, second = child.together([preview.Call(side, src, tmp_path, "rules") for side in ("base", "pr")])

    assert first == second
    assert first
    assert sorted(p.name for p in tmp_path.glob("*.out.json")) == ["01-base-rules.out.json", "02-pr-rules.out.json"]


def _db_at(path: Path, revision: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num TEXT NOT NULL)")
        conn.execute("DELETE FROM alembic_version")
        conn.execute("INSERT INTO alembic_version VALUES (?)", (revision,))


def _revision(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def test_base_copy_is_taken_before_the_branch_upgrades_the_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本分支带基线没有的迁移: 挑片升过 data 之后, 基线的副本仍是在用库的版本."""
    migrations = preview.REPO_ROOT / "src" / "amane" / "db" / "migrations"
    in_use, newer = "b7e2f4a19c83", ScriptDirectory(str(migrations)).get_current_head()
    assert newer is not None
    source = tmp_path / "source"
    _db_at(source / "amane.db", in_use)
    (source / "config.toml").write_text("", encoding="utf-8")
    src = tmp_path / "base-src"
    shutil.copytree(migrations, src / "amane" / "db" / "migrations")
    for path in (src / "amane" / "db" / "migrations" / "versions").glob(f"{newer}*.py"):
        path.unlink()
    seen: dict[str, str] = {}

    class Runner(FakeRunner):
        def together(self, calls: Any) -> list[Any]:
            self.batches.append(list(calls))
            out: list[Any] = []
            for call in calls:
                if call.op == "rules":
                    rule = {"id": "r", "subject": "movie", "affected_only": False, "plans": [], "reparse": []}
                    out.append([] if call.side == "base" else [rule])
                elif call.op == "pick":
                    _db_at(call.data_dir / "amane.db", newer)  # 子进程升库
                    out.append({"ids": [1], "picked_by": {}, "refetch": [], "pending_elsewhere": []})
                else:
                    seen[call.side] = _revision(call.data_dir / "amane.db")
                    out.append({})
            return out

    monkeypatch.setattr(preview, "Runner", lambda run_dir, *_: Runner(run_dir))
    monkeypatch.setattr(preview, "git", lambda *args: "x")
    monkeypatch.setattr(preview, "export_source", lambda ref, target: src)

    out = preview.run(
        preview.parse_args(["--data-dir", str(source), "--work-dir", str(tmp_path / "work"), "--shards", "1"])
    )

    assert seen == {"base": in_use, "pr": newer}
    notes = json.loads(out.read_text(encoding="utf-8"))["notes"]
    assert any("迁移不同" in note for note in notes)
    assert not any("没有升级" in note for note in notes)


def test_a_database_newer_than_the_code_is_left_as_it_is(tmp_path: Path) -> None:
    src = preview.REPO_ROOT / "src"
    _db_at(tmp_path / "amane.db", "ffffffffffff")

    assert preview.db_newer_than(tmp_path, src)
    preview.upgrade_copy(tmp_path, src)

    assert _revision(tmp_path / "amane.db") == "ffffffffffff"
    _db_at(tmp_path / "amane.db", "b7e2f4a19c83")
    assert not preview.db_newer_than(tmp_path, src)


_GUARDED = """
import sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[3])
from scripts import recompute_preview as preview
from amane.app import recompute_worker
from amane.media import ResourceStore

source, copy = Path(sys.argv[1]), Path(sys.argv[2])
preview.use_source_images(source)
store = SimpleNamespace(data_dir=copy, _base_dir=copy / "resources")
found = ResourceStore.full_path(store, SimpleNamespace(file_path="ab/x.jpg"))
assert found == source / "resources" / "ab" / "x.jpg", found
assert found.read_bytes() == b"image"
assert ResourceStore.full_path(store, SimpleNamespace(file_path="ab/new.jpg")) == copy / "resources" / "ab" / "new.jpg"
for attempt in (
    lambda: found.write_bytes(b"x"),
    lambda: found.open("ab"),
    lambda: found.unlink(),
    lambda: found.replace(copy / "moved.jpg"),
    lambda: (source / "resources" / "cd").mkdir(),
    lambda: sqlite3.connect(source / "amane.db"),
):
    try:
        attempt()
    except PermissionError:
        continue
    raise AssertionError("写进了在用目录")
(copy / "ok.txt").write_text("x")
sqlite3.connect((source / "amane.db").as_uri() + "?mode=ro", uri=True).close()
"""


def test_children_read_the_images_in_use_and_cannot_write_there(tmp_path: Path) -> None:
    source, copy = tmp_path / "source", tmp_path / "copy"
    (source / "resources" / "ab").mkdir(parents=True)
    (source / "resources" / "ab" / "x.jpg").write_bytes(b"image")
    _db_at(source / "amane.db", "b7e2f4a19c83")
    (copy / "resources").mkdir(parents=True)

    done = subprocess.run(
        [sys.executable, "-c", _GUARDED, str(source), str(copy), str(preview.REPO_ROOT)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert (source / "resources" / "ab" / "x.jpg").read_bytes() == b"image"


@pytest.mark.parametrize(
    ("stored", "compared", "sensitive", "expected"),
    [
        ("plain", "older", False, False),  # 旧版规则记的、结论与规则无关: 不算没比过
        ("plain", "older", True, True),
        ("plain", "current", False, False),
        ("plain", None, False, True),
        ("duga", None, False, False),  # 现用就是 DUGA 图且从没比过: 维持现状
    ],
)
def test_reason_follows_whether_the_covers_count_as_compared(
    stored: str, compared: str | None, sensitive: bool, expected: bool
) -> None:
    plain, duga = "https://pics.dmm.co.jp/a.jpg", "https://pic.duga.jp/a.jpg"
    candidate = AggregatedMetadata(number="X-1", thumb_urls=[plain], duga_covers=[duga])
    digests = {
        "older": drift._covers_digest(candidate, None),
        "current": drift.covers_digest(candidate),
        None: None,
    }
    record = drift.Materialized(inputs="i", outputs="o", covers=digests[compared], covers_rule_sensitive=sensitive)
    url = plain if stored == "plain" else duga

    assert preview.covers_uncompared(drift, url, candidate, record) is expected
    assert "取舍过" in preview.image_kind(duga, bare=False, recompare=False, listed=True)
    assert "换首张" in preview.image_kind(duga, bare=False, recompare=False)


def test_discard_counts_tell_a_problem_from_nothing_to_move() -> None:
    nothing = SimpleNamespace(entering=(), leaving=(), problem=None, problem_libraries=())
    refused = SimpleNamespace(entering=(), leaving=(), problem="library_in_use", problem_libraries=("甲",))

    counts = {"entering": 0, "leaving": 0, "leaving_without_home": 0}
    assert preview.discard_counts(nothing) == counts
    assert preview.discard_counts(refused) == counts | {"problem": "library_in_use", "problem_libraries": ["甲"]}


def test_compilation_rows_compare_both_sides() -> None:
    base = {"AAA-1|合集种类": "selection stated", "AAA-1|收录 BBB-1": "stated", "AAA-2|合集标签": "合集"}
    pr = {
        "AAA-1|合集种类": "selection stated",
        "AAA-1|收录 BBB-1": "confirmed 声纹",
        "BBB-1|内容在库 AAA-1": "candidate x",
    }

    rows = preview.compilation_rows(base, pr)

    assert [(r["target"], r["field"], r["before"], r["after"]) for r in rows] == [
        ("AAA-1", "收录 BBB-1", "stated", "confirmed 声纹"),
        ("AAA-2", "合集标签", "合集", ""),
        ("BBB-1", "内容在库 AAA-1", "", "candidate x"),
    ]
    assert preview.overlap_stats(pr) == {"candidate": 1}


def test_sound_pairs_copy_keeps_only_small_tables(tmp_path: Path) -> None:
    source, copy = tmp_path / "source.db", tmp_path / "copy.db"
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE prints (film TEXT, data BLOB)")
        conn.execute("CREATE TABLE pairs (compilation TEXT, source TEXT, PRIMARY KEY (compilation, source))")
        conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO prints VALUES ('a1', x'00')")
        conn.execute("INSERT INTO pairs VALUES ('a1', 'b1')")

    preview.copy_sound_pairs(source, copy)

    with closing(sqlite3.connect(copy)) as conn:
        assert {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            "pairs",
            "state",
        }
        assert conn.execute("SELECT * FROM pairs").fetchall() == [("a1", "b1")]
    preview.copy_sound_pairs(tmp_path / "missing.db", tmp_path / "none.db")
    assert not (tmp_path / "none.db").exists()


def test_placement_rows_list_only_changed_destinations() -> None:
    def put(dest: str) -> dict[str, str]:
        return {"number": "AAA-1", "library": "单集", "dest": dest}

    rows = preview.placement_rows({"1": put("/a"), "2": put("/a")}, {"1": put("/a"), "2": put("/b")})

    assert [(r["target"], r["before"], r["after"]) for r in rows] == [("AAA-1 (文件 2)", "/a", "/b")]


def test_series_rows_are_grouped_by_catalog() -> None:
    targets = ["系列清单 12 AAA-1", "系列清单 12 AAA-1", "系列清单 3 BBB-1", "系列清单 12 AAA-2", "CCC-1"]

    assert preview.series_by_catalog([{"target": target} for target in targets]) == {"3": 1, "12": 2}
