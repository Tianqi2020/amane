"""变性/伪娘类演员标记表迁移: 建表、往返、随影片 / 演员删除级联."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

PREVIOUS, TARGET = "c7a4e19d5b82", "b249b76ba0c9"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_upgrade_creates_flag_tables_and_downgrade_drops_them(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert "movie_performer_flags" not in inspect(conn).get_table_names()
    command.upgrade(alembic_cfg, TARGET)
    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
        assert {"movie_performer_flags", "actor_performer_flags"} <= tables
        columns = {c["name"] for c in inspect(conn).get_columns("movie_performer_flags")}
        assert {
            "metadata_id",
            "level",
            "prompted",
            "categories",
            "category_conflict",
            "evidence",
            "category_bases",
        } <= columns
    command.downgrade(alembic_cfg, PREVIOUS)
    with engine.connect() as conn:
        assert "movie_performer_flags" not in inspect(conn).get_table_names()
        assert "actor_performer_flags" not in inspect(conn).get_table_names()
        assert conn.execute(text("SELECT count(*) FROM metadata")).scalar() == 0
