"""identity_reviews: verdict 可空 + prior_findings; 存量「重新核对通过」行的旧结论搬进 prior_findings 再清空."""

import json
from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "191de1bfc67b"
_TARGET = "c7a3e5b19d40"
_INSERT_LIBRARY = (
    "INSERT INTO libraries "
    "(name, path, automation, recursive, patterns, move_mode, video_template, write_nfo, "
    "copy_resources, trailer_pattern, blacklist_patterns, subtitle_extensions, min_file_size) "
    "VALUES ('t', :path, 'SCRAPE', 1, '[]', 'MOVE', '{number}.{ext}', 1, "
    "'[]', '', '[]', '[\".srt\"]', 0)"
)


def test_upgrade_moves_old_finding_of_rechecked_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(_INSERT_LIBRARY), {"path": str(tmp_path)})
        library_id = conn.execute(text("SELECT id FROM libraries")).scalar_one()
        conn.execute(
            text(
                "INSERT INTO metadata (number, created_at, updated_at) VALUES ('MOON-003', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        meta_id = conn.execute(text("SELECT id FROM metadata")).scalar_one()
        for name, resolution, status in (("A", "RECHECKED", "RESOLVED"), ("B", None, "PENDING")):
            conn.execute(
                text(
                    "INSERT INTO media_files (path, status, library_id, created_at, updated_at, mosaic) VALUES "
                    "(:path, 'PENDING', :lib, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'CENSORED')"
                ),
                {"path": f"/m/{name}.mp4", "lib": library_id},
            )
            media_id = conn.execute(
                text("SELECT id FROM media_files WHERE path = :p"), {"p": f"/m/{name}.mp4"}
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO identity_reviews (media_file_id, kind, metadata_id, verdict, confidence, reason, "
                    "file_duration, difference_reasons, differences, status, resolution, created_at, updated_at) VALUES "
                    "(:m, 'NFO', :meta, 'NO', 0.8, '旧理由', 60, :dr, :d, :st, :res, "
                    "'2026-01-01 00:00:00', '2026-01-02 00:00:00')"
                ),
                {
                    "m": media_id,
                    "meta": meta_id,
                    "dr": json.dumps(["actors_disjoint"]),
                    "d": json.dumps([{"field": "actors"}]),
                    "st": status,
                    "res": resolution,
                },
            )

    command.upgrade(cfg, _TARGET)

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("identity_reviews")}
        assert columns["verdict"]["nullable"] is True and "prior_findings" in columns
        rows = {
            r.path: r
            for r in conn.execute(
                text(
                    "SELECT m.path, r.verdict, r.reason, r.differences, r.prior_findings, r.file_duration, "
                    "r.confidence, r.difference_reasons "
                    "FROM identity_reviews r JOIN media_files m ON m.id = r.media_file_id"
                )
            ).all()
        }
    done, pending = rows["/m/A.mp4"], rows["/m/B.mp4"]
    assert done.verdict is None and done.reason == "" and json.loads(done.differences) == []
    assert done.file_duration is None and done.confidence is None and json.loads(done.difference_reasons) == []
    prior = json.loads(done.prior_findings)
    assert [(p["verdict"], p["reason"], p["differences"]) for p in prior] == [("no", "旧理由", [{"field": "actors"}])]
    assert prior[0]["settled_at"] == "2026-01-02T00:00:00+00:00"  # 与运行时一致: ISO 带时区
    # 待确认的行不动.
    assert pending.verdict == "NO" and pending.reason == "旧理由" and pending.prior_findings is None

    command.downgrade(cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "prior_findings" not in {c["name"] for c in inspect(conn).get_columns("identity_reviews")}
        assert conn.execute(text("SELECT count(*) FROM identity_reviews WHERE verdict IS NULL")).scalar_one() == 0
        restored = conn.execute(
            text(
                "SELECT verdict, confidence, reason, file_duration, difference_reasons, differences "
                "FROM identity_reviews r JOIN media_files m ON m.id = r.media_file_id WHERE m.path = '/m/A.mp4'"
            )
        ).one()
    # 降级把旧结论逐字段写回, 不丢.
    assert (restored.verdict, restored.confidence, restored.reason, restored.file_duration) == ("NO", 0.8, "旧理由", 60)
    assert json.loads(restored.difference_reasons) == ["actors_disjoint"]
    assert json.loads(restored.differences) == [{"field": "actors"}]

    # 再升级一次: prior_findings 与第一次一致, 不出现空记录.
    command.upgrade(cfg, _TARGET)
    with engine.connect() as conn:
        again = conn.execute(
            text(
                "SELECT r.prior_findings FROM identity_reviews r JOIN media_files m ON m.id = r.media_file_id "
                "WHERE m.path = '/m/A.mp4'"
            )
        ).scalar_one()
    assert json.loads(again) == prior
