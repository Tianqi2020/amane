"""字幕判定列: 迁移不改存量, 只加两列并删掉文件名标记列.

存量行的 `has_external_subtitle` (第一层事实) 原样保留, `chinese_subtitle` 为空 (未判定),
生效值 `coalesce(chinese_subtitle, has_external_subtitle)` 因此沿用旧值, 判定由库扫描逐步补上.
"""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from amane.db import MediaFile
from tests.helpers import alembic_config

_PREVIOUS = "b3e8d2a47c15"
_TARGET = "191de1bfc67b"
_INSERT_LIBRARY = (
    "INSERT INTO libraries "
    "(name, path, automation, recursive, patterns, move_mode, video_template, write_nfo, "
    "copy_resources, trailer_pattern, blacklist_patterns, subtitle_extensions, min_file_size) "
    "VALUES ('t', :path, 'SCRAPE', 1, '[]', 'MOVE', '{number}.{ext}', 1, "
    "'[]', '', '[]', '[\".srt\"]', 0)"
)


def test_upgrade_keeps_rows_and_leaves_judgement_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text(_INSERT_LIBRARY), {"path": str(tmp_path)})
        library_id = conn.execute(text("SELECT id FROM libraries")).scalar_one()
        for name, fact, in_name in (("A-1", 1, 0), ("B-2", 0, 1), ("C-3", 0, 0)):
            conn.execute(
                text(
                    "INSERT INTO media_files (path, status, library_id, created_at, updated_at, mosaic, "
                    "has_external_subtitle, has_subtitle_in_name) VALUES "
                    "(:path, 'PENDING', :lib, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'CENSORED', :fact, :in_name)"
                ),
                {"path": f"/m/{name}.mp4", "lib": library_id, "fact": fact, "in_name": in_name},
            )

    command.upgrade(cfg, _TARGET)

    with engine.connect() as conn:
        columns = {column["name"] for column in inspect(conn).get_columns("media_files")}
        assert {"has_external_subtitle", "chinese_subtitle", "subtitle_judgement"} <= columns
        assert "has_subtitle_in_name" not in columns
        indexes = {index["name"] for index in inspect(conn).get_indexes("media_files")}
        assert "ix_media_files_chinese_subtitle" in indexes
        assert "ix_media_files_has_subtitle_in_name" not in indexes
        rows = {
            row.path: row
            for row in conn.execute(
                text("SELECT path, has_external_subtitle, chinese_subtitle, subtitle_judgement FROM media_files")
            ).all()
        }
        # 存量事实不动 (包括「有字幕文件」为真的行), 判定为空.
        assert [bool(rows[f"/m/{name}.mp4"].has_external_subtitle) for name in ("A-1", "B-2", "C-3")] == [
            True,
            False,
            False,
        ]
        assert all(row.chinese_subtitle is None and row.subtitle_judgement is None for row in rows.values())
        # 生效值与 SQL 谓词都沿用旧值.
        effective = conn.execute(
            text(
                "SELECT path FROM media_files "
                "WHERE coalesce(chinese_subtitle, has_external_subtitle) IS 1 ORDER BY path"
            )
        ).all()
        assert [row.path for row in effective] == ["/m/A-1.mp4"]

    command.downgrade(cfg, _PREVIOUS)

    with engine.connect() as conn:
        columns = {column["name"] for column in inspect(conn).get_columns("media_files")}
        assert {"has_subtitle_in_name", "has_external_subtitle"} <= columns
        assert not columns & {"chinese_subtitle", "subtitle_judgement"}
        indexes = {index["name"] for index in inspect(conn).get_indexes("media_files")}
        assert "ix_media_files_chinese_subtitle" not in indexes
        rows = {
            row.path: row.has_external_subtitle
            for row in conn.execute(text("SELECT path, has_external_subtitle FROM media_files")).all()
        }
        assert [bool(rows[f"/m/{name}.mp4"]) for name in ("A-1", "B-2", "C-3")] == [True, False, False]

    engine.dispose()


def test_model_has_the_migrated_columns() -> None:
    assert {"chinese_subtitle", "subtitle_judgement"} <= set(MediaFile.__table__.columns.keys())  # type: ignore[attr-defined]
