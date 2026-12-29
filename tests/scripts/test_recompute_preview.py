"""scripts/recompute_preview.py: 两侧重算结果归类成 data-change 清单."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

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
