"""迁移: 新增 organize_history 表 (整理成功后持久记录视频从哪来)."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "7192fb1c478c"
_TARGET = "b82ad8446b51"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_organize_history_upgrade_and_downgrade(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert not conn.execute(text("SELECT name FROM sqlite_master WHERE name = 'organize_history'")).all()

    command.upgrade(alembic_cfg, _TARGET)

    with engine.begin() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(organize_history)"))}
        assert {
            "media_file_id",
            "source_library_id",
            "source_path",
            "dest_path",
            "organized_at",
            "cleaned_at",
        } <= columns
        assert {row[1] for row in conn.execute(text("PRAGMA index_list(organize_history)"))} == {
            "ix_organize_history_media_file_id",
            "ix_organize_history_source_library_id",
        }
        conn.execute(
            text(
                "INSERT INTO organize_history (media_file_id, source_library_id, source_path, dest_path, organized_at)"
                " VALUES (1, 1, 'a/x.mp4', 'b/x.mp4', CURRENT_TIMESTAMP)"
            )
        )
        assert conn.execute(text("SELECT backfilled, cleaned_at FROM organize_history")).all() == [(0, None)]

    command.downgrade(alembic_cfg, _PREVIOUS)

    with engine.connect() as conn:
        assert not conn.execute(text("SELECT name FROM sqlite_master WHERE name = 'organize_history'")).all()
    engine.dispose()
