"""Metadata.rating 列迁移: 新增列并按旧口径 (scores 首值) 回填."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

PREVIOUS, TARGET = "c8a631dd9286", "aaeaf5996ffa"

_INSERT = (
    "INSERT INTO metadata (number, content_type, tags, actors, directors, poster_urls, thumb_urls, trailer_urls, "
    "extrafanart_urls, scores, external_ids, source_urls, field_sources, raw, locked_fields, created_at, updated_at) "
    "VALUES (:number, 'MOSAIC', '[]', '[]', '[]', '[]', '[]', '[]', '{}', :scores, '{}', '{}', '{}', '{}', '[]', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_rating_backfilled_with_first_score(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    rows = {
        "FIRST": '{"dmm": 4.5, "javdb": 9.0}',
        "EMPTY": "{}",
        "NULLCOL": None,
        "JSONNULL": "null",
    }
    with engine.begin() as conn:
        for number, scores in rows.items():
            conn.execute(text(_INSERT), {"number": number, "scores": scores})

    command.upgrade(alembic_cfg, TARGET)
    with engine.connect() as conn:
        assert "rating" in {column["name"] for column in inspect(conn).get_columns("metadata")}
        ratings = dict(conn.execute(text("SELECT number, rating FROM metadata")).all())
    assert ratings == {"FIRST": 4.5, "EMPTY": None, "NULLCOL": None, "JSONNULL": None}

    command.downgrade(alembic_cfg, PREVIOUS)
    with engine.connect() as conn:
        assert "rating" not in {column["name"] for column in inspect(conn).get_columns("metadata")}
    engine.dispose()
