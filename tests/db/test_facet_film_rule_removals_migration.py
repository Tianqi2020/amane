"""迁移: 新增 facet_film_rule_removals (同步删掉的兄弟逐片结论, 撤回时补回); 回退只删这张表, 逐片结论不动."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "b3e8d2a47c15"
_TARGET = "c7a4e19d5b82"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_upgrade_creates_the_table_and_downgrade_keeps_film_rules(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert "facet_film_rule_removals" not in inspect(conn).get_table_names()

    command.upgrade(alembic_cfg, _TARGET)
    with engine.connect() as conn:
        inspector = inspect(conn)
        assert "facet_film_rule_removals" in inspector.get_table_names()
        assert {"kind", "metadata_id", "source_name", "target_name", "removed_by_task_id"} <= {
            c["name"] for c in inspector.get_columns("facet_film_rule_removals")
        }
        assert {"ix_facet_film_rule_removals_removed_by_task_id", "ix_facet_film_rule_removals_metadata_id"} <= {
            i["name"] for i in inspector.get_indexes("facet_film_rule_removals")
        }
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO facet_film_rules (kind, metadata_id, source_name, target_name, created_at) "
                "VALUES ('PUBLISHER', 1, 'a', 'A', CURRENT_TIMESTAMP)"
            )
        )

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "facet_film_rule_removals" not in inspect(conn).get_table_names()
        assert conn.execute(text("SELECT source_name, target_name FROM facet_film_rules")).all() == [("a", "A")]
    engine.dispose()
