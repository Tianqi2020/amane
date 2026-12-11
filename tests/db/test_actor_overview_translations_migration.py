"""迁移: 新增 actor_overview_translations / actor_push_marks; 现有库无损升级, 演员与简介原样保留, 降级只丢这两张第二层表."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "7192fb1c478c"
_TARGET = "8c353bc6807f"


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
    assert {"actor_id", "source_hash", "status", "translated_text", "model", "prompt_digest", "translated_at"} <= cols
    assert "source_text" not in cols  # 原文只存在 actors.overview (第一层), 不复制
    pk = insp.get_pk_constraint("actor_overview_translations")["constrained_columns"]
    assert pk == ["actor_id", "source_hash"]
    assert "actor_push_marks" in insp.get_table_names()
    assert "overview_hash" in {c["name"] for c in insp.get_columns("actors")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT overview FROM actors WHERE name='A'")).scalar_one() == "さつき恵奈は女優。"
        # 现有演员的原文哈希被回填, 与运行时的算法一致
        from amane.utils.text import overview_source_hash

        assert conn.execute(
            text("SELECT overview_hash FROM actors WHERE name='A'")
        ).scalar_one() == overview_source_hash("さつき恵奈は女優。")
        assert conn.execute(text("SELECT count(*) FROM actor_overview_translations")).scalar_one() == 0


def test_downgrade_drops_only_the_new_tables(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    engine = _engine(alembic_cfg)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO actors (name, overview, created_at, updated_at) VALUES ('B', 'x', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )

    command.downgrade(alembic_cfg, _PREVIOUS)

    tables = inspect(engine).get_table_names()
    assert "actor_overview_translations" not in tables and "actor_push_marks" not in tables
    assert "overview_hash" not in {c["name"] for c in inspect(engine).get_columns("actors")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM actors")).scalar_one() == 1


def test_single_migration_head(alembic_cfg: Config) -> None:
    assert len(ScriptDirectory.from_config(alembic_cfg).get_heads()) == 1
