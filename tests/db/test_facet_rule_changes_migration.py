"""迁移: 新增 facet_rule_changes (同步每次写规则的前后值) 与 facet_name_reverts (撤销过标记); 回退只删这两张表, 规则与库里的名字不动."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "cdcad1ca2a6f"
_TARGET = "b3e8d2a47c15"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_upgrade_creates_both_tables_with_their_indexes(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert "facet_rule_changes" not in inspect(conn).get_table_names()

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        inspector = inspect(conn)
        assert {"facet_rule_changes", "facet_name_reverts", "facet_film_rules"} <= set(inspector.get_table_names())
        columns = {c["name"] for c in inspector.get_columns("facet_rule_changes")}
        assert {"task_id", "kind", "source_name", "change", "before_target", "after_evidence"} <= columns
        assert {"ix_facet_rule_changes_task_id", "ix_facet_name_reverts_kind"} <= {
            i["name"] for t in ("facet_rule_changes", "facet_name_reverts") for i in inspector.get_indexes(t)
        }
    engine.dispose()


def test_downgrade_drops_only_the_two_tables_and_keeps_rules(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO facet_rules (kind, source_name, action, target_name, origin, created_at, updated_at) "
                "VALUES ('STUDIO', 'a', 'ALIAS', 'A', 'R18DEV', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )

    command.downgrade(alembic_cfg, _PREVIOUS)

    with engine.connect() as conn:
        assert not {"facet_rule_changes", "facet_name_reverts", "facet_film_rules"} & set(
            inspect(conn).get_table_names()
        )
        assert conn.execute(text("SELECT source_name, target_name FROM facet_rules")).all() == [("a", "A")]
    engine.dispose()
