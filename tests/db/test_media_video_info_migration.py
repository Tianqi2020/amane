"""media_files 新增实测画面大小 / 帧率与手动立体排布三列: 全部可空, 存量行不回填 (读取由库扫描补齐)."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "0be4eedc5266"
_TARGET = "3287585ce514"
_NEW_COLUMNS = {"video_width", "video_height", "video_frame_rate", "stereo_format"}


def test_video_info_columns_added_nullable(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{tmp_path / 'migrate.db'}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO libraries "
                "(name, path, automation, recursive, patterns, move_mode, video_template, write_nfo, "
                "copy_resources, trailer_pattern, blacklist_patterns, subtitle_extensions, min_file_size) "
                "VALUES ('l', '/x', 'SCRAPE', 1, '[]', 'MOVE', '{number}.{ext}', 1, '[]', '', '[]', '[]', 0)"
            )
        )
        library_id = conn.execute(text("SELECT id FROM libraries")).scalar_one()
        conn.execute(
            text(
                "INSERT INTO media_files (path, status, library_id, created_at, updated_at, definition) "
                "VALUES ('/x/A-1-1080p.mp4', 'PENDING', :lib, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '1080p')"
            ),
            {"lib": library_id},
        )

    command.upgrade(cfg, _TARGET)

    with engine.connect() as conn:
        columns = {column["name"]: column for column in inspect(conn).get_columns("media_files")}
        assert columns.keys() >= _NEW_COLUMNS
        assert all(columns[name]["nullable"] for name in _NEW_COLUMNS)
        row = conn.execute(
            text("SELECT video_width, video_height, video_frame_rate, stereo_format, definition FROM media_files")
        ).one()
        assert tuple(row) == (None, None, None, None, "1080p")

    command.downgrade(cfg, _PREVIOUS)

    with engine.connect() as conn:
        assert not _NEW_COLUMNS & {column["name"] for column in inspect(conn).get_columns("media_files")}
