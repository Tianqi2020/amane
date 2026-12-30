"""删除影片的归档证据: 只认 ``reason == film_deleted`` 的行, 坏行与别的原因忽略, 没有目录返回空集."""

import json
from pathlib import Path

import pytest

from amane.javlibrary_sync.evidence import DeletedArchive


def _write(path: Path, *rows: object) -> None:
    path.write_text(
        "\n".join(row if isinstance(row, str) else json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )


def test_only_film_deleted_rows_count_and_numbers_are_normalized(tmp_path: Path) -> None:
    _write(
        tmp_path / "raw-snapshots-202611.jsonl",
        {"reason": "film_deleted", "subject": " abc-001 "},
        {"reason": "merged", "subject": "MRG-002"},
        {"reason": "film_deleted", "subject": None},
        "not json but film_deleted",
        {"reason": "film_deleted", "subject": 5},
    )
    _write(tmp_path / "raw-snapshots-202612.jsonl", {"reason": "film_deleted", "subject": "XYZ-003"})
    (tmp_path / "other.jsonl").write_text(json.dumps({"reason": "film_deleted", "subject": "NO-1"}), encoding="utf-8")

    assert DeletedArchive().numbers(tmp_path) == {"ABC-001", "XYZ-003"}


@pytest.mark.parametrize("missing", ["nothing", ""])
def test_missing_or_empty_archive_directory_gives_empty_set(tmp_path: Path, missing: str) -> None:
    assert DeletedArchive().numbers(tmp_path / missing / "x" if missing else tmp_path) == set()
