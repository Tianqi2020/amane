"""Metadata 实体发售日 / 配信日两列迁移."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

PREVIOUS, TARGET = "a9072f74757d", "c8a631dd9286"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_release_kinds_columns_added_and_old_rows_kept(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO metadata (number, content_type, release, tags, actors, directors, poster_urls, "
                "thumb_urls, trailer_urls, extrafanart_urls, scores, external_ids, source_urls, field_sources, "
                "raw, locked_fields, created_at, updated_at) "
                "VALUES ('AAA-001', 'MOSAIC', '2024-01-02', '[]', '[]', '[]', '[]', '[]', '[]', '{}', '{}', '{}', "
                "'{}', '{}', '{}', '[]', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )

    command.upgrade(alembic_cfg, TARGET)
    with engine.connect() as conn:
        columns = {column["name"] for column in inspect(conn).get_columns("metadata")}
        assert {"release_physical", "release_digital"} <= columns
        row = conn.execute(text("SELECT release, release_physical, release_digital FROM metadata")).one()
        assert row == ("2024-01-02", None, None)

    command.downgrade(alembic_cfg, PREVIOUS)
    with engine.connect() as conn:
        columns = {column["name"] for column in inspect(conn).get_columns("metadata")}
        assert "release_physical" not in columns and "release_digital" not in columns
    engine.dispose()
