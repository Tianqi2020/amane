"""迁移: 新增 actor_overview_translations; 现有库无损升级, 演员与简介原样保留, 降级只丢记录表."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "c5e8a7d1b3f2"
_TARGET = "a7c31e9d5b02"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _engine(cfg: Config) -> Any:
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    return create_engine(url)


def test_upgrade_keeps_existing_actors_and_creates_table(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    engine = _engine(alembic_cfg)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO actors (name, overview, created_at, updated_at)"
                " VALUES ('A', 'さつき恵奈は女優。', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
    assert "actor_overview_translations" not in inspect(engine).get_table_names()

    command.upgrade(alembic_cfg, _TARGET)

    insp = inspect(engine)
    assert "actor_overview_translations" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("actor_overview_translations")}
    assert {"actor_id", "status", "source_text", "source_site", "source_fetched_at", "translated_text"} <= cols
    with engine.connect() as conn:
        assert conn.execute(text("SELECT overview FROM actors WHERE name='A'")).scalar_one() == "さつき恵奈は女優。"
        assert conn.execute(text("SELECT count(*) FROM actor_overview_translations")).scalar_one() == 0


def test_downgrade_drops_only_the_new_table(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    engine = _engine(alembic_cfg)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO actors (name, overview, created_at, updated_at) VALUES ('B', 'x', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )

    command.downgrade(alembic_cfg, _PREVIOUS)

    assert "actor_overview_translations" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM actors")).scalar_one() == 1
