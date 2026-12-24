"""(fork) 影片字段的改前改后能从接口读到."""

from pathlib import Path

from amane.db.raw_archive import get_archive_dir, read_field_changes, record_field_change, set_archive_dir


def test_read_field_changes_newest_first_for_one_film(tmp_path: Path) -> None:
    previous = get_archive_dir()
    set_archive_dir(tmp_path)
    try:
        for before, after in (("甲", "乙"), ("乙", "丙")):
            record_field_change(
                kind="metadata",
                subject_id=1,
                subject="AAA-001",
                field="title",
                before=before,
                after=after,
                source="manual",
            )
        record_field_change(
            kind="metadata", subject_id=12, subject="AAA-002", field="title", before="x", after="y", source="manual"
        )
        (tmp_path / "field-changes-200001.jsonl").write_text('"subject_id":1, broken\n', encoding="utf-8")

        assert [(r["before"], r["after"]) for r in read_field_changes("metadata", 1, 10)] == [
            ("乙", "丙"),
            ("甲", "乙"),
        ]
        assert [r["after"] for r in read_field_changes("metadata", 1, 1)] == ["丙"]
        assert read_field_changes("actor", 1, 10) == []
    finally:
        set_archive_dir(previous)
