"""Metadata.user_rating 列迁移: 新增可空列, 既有行为空, 回退删除该列."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

PREVIOUS, TARGET = "ce11ed57f4a7", "22b1696965b1"

_INSERT = (
    "INSERT INTO metadata (number, content_type, tags, actors, directors, poster_urls, thumb_urls, trailer_urls, "
    "extrafanart_urls, scores, external_ids, source_urls, field_sources, raw, locked_fields, created_at, updated_at) "
    "VALUES ('OLD-1', 'MOSAIC', '[]', '[]', '[]', '[]', '[]', '[]', '{}', '{}', '{}', '{}', '{}', '{}', '[]', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_user_rating_column_added_nullable_and_downgraded(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(_INSERT))

    command.upgrade(alembic_cfg, TARGET)
    with engine.connect() as conn:
        columns = {column["name"]: column for column in inspect(conn).get_columns("metadata")}
        assert columns["user_rating"]["nullable"] is True
        assert conn.execute(text("SELECT user_rating FROM metadata WHERE number = 'OLD-1'")).scalar() is None

    command.downgrade(alembic_cfg, PREVIOUS)
    with engine.connect() as conn:
        assert "user_rating" not in {column["name"] for column in inspect(conn).get_columns("metadata")}
    engine.dispose()
